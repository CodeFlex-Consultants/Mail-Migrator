"""SQLite-based durable copy journal."""
from __future__ import annotations
from collections import OrderedDict
from datetime import datetime
import hashlib
import logging
from pathlib import Path
import re
import sqlite3
from .config import Settings
from .types import TransferState
from .exceptions import ConfigurationError, DestinationBindingError, LedgerConsistencyError
from .utils import secure_sqlite_connect, restrict_sqlite_journal_permissions, configure_sqlite_pragmas, chunks
from .constants import LEDGER_GMAIL_ID_CHUNK_SIZE, LEDGER_TRANSFER_CHUNK_SIZE, ACCOUNT_ID_LENGTH

logger = logging.getLogger(__name__)

LEDGER_SCHEMA_VERSION = 1

_SCHEMA_MIGRATIONS: dict[int, callable] = {}

# Schema migrations are registered here as needed. To add a migration:
# 1. Define a function: def _migrate_vN(db: sqlite3.Connection) -> None: ...
# 2. Register it: _SCHEMA_MIGRATIONS[N] = _migrate_vN
# 3. Increment LEDGER_SCHEMA_VERSION above

COPIED_TABLE_SCHEMA = """
    source_host TEXT NOT NULL,
    source_email TEXT NOT NULL,
    target_email TEXT NOT NULL,
    source_folder TEXT NOT NULL,
    source_uidvalidity INTEGER NOT NULL,
    source_uid INTEGER NOT NULL,
    target_folder TEXT NOT NULL,
    copied_at TEXT NOT NULL,
    PRIMARY KEY (
        source_host, source_email, target_email, source_folder,
        source_uidvalidity, source_uid, target_folder
    )
"""

GMAIL_MESSAGE_SEEN_SCHEMA = """
    source_host TEXT NOT NULL, source_email TEXT NOT NULL,
    target_email TEXT NOT NULL, gmail_id TEXT NOT NULL,
    PRIMARY KEY (source_host, source_email, target_email, gmail_id)
"""

SOURCE_TRASHED_SCHEMA = """
    source_host TEXT NOT NULL, source_email TEXT NOT NULL,
    target_email TEXT NOT NULL, source_folder TEXT NOT NULL,
    source_uidvalidity INTEGER NOT NULL, source_uid INTEGER NOT NULL,
    target_folder TEXT NOT NULL, fingerprint TEXT NOT NULL, trashed_at TEXT NOT NULL,
    PRIMARY KEY (source_host, source_email, target_email,
                 source_folder, source_uidvalidity, source_uid, target_folder)
"""

SOURCE_MOVE_INTENTS_SCHEMA = """
    source_host TEXT NOT NULL, source_email TEXT NOT NULL,
    target_email TEXT NOT NULL, source_folder TEXT NOT NULL,
    source_uidvalidity INTEGER NOT NULL, source_uid INTEGER NOT NULL,
    target_folder TEXT NOT NULL, fingerprint TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (source_host, source_email, target_email,
                 source_folder, source_uidvalidity, source_uid, target_folder)
"""

MIGRATION_SCOPES_SCHEMA = """
    source_host TEXT NOT NULL, source_email TEXT NOT NULL, target_email TEXT NOT NULL,
    target_host TEXT NOT NULL, source_provider TEXT NOT NULL, target_provider TEXT NOT NULL,
    PRIMARY KEY(source_host, source_email, target_email)
"""

TRANSFERS_SCHEMA = """
    source_host TEXT NOT NULL, source_email TEXT NOT NULL, target_email TEXT NOT NULL,
    source_folder TEXT NOT NULL, source_uidvalidity INTEGER NOT NULL, source_uid INTEGER NOT NULL,
    target_folder TEXT NOT NULL, status TEXT NOT NULL, payload_sha256 TEXT,
    target_uidvalidity INTEGER, target_uid INTEGER, updated_at TEXT NOT NULL,
    PRIMARY KEY(source_host, source_email, target_email, source_folder,
                source_uidvalidity, source_uid, target_folder)
"""

GMAIL_IMPORTS_SCHEMA = """
    source_host TEXT NOT NULL, source_email TEXT NOT NULL, target_email TEXT NOT NULL,
    gmail_id TEXT NOT NULL, target_gmail_id TEXT,
    PRIMARY KEY(source_host, source_email, target_email, gmail_id)
"""

VALID_TRANSITIONS: dict[TransferState, frozenset[TransferState]] = {
    TransferState.UPLOADING: frozenset({TransferState.ACKNOWLEDGED, TransferState.VERIFIED}),
    TransferState.ACKNOWLEDGED: frozenset({TransferState.VERIFIED}),
    TransferState.VERIFIED: frozenset(),
}

TRANSFERS_UPSERT_SQL = '''INSERT INTO transfers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(source_host, source_email, target_email, source_folder,
                source_uidvalidity, source_uid, target_folder)
    DO UPDATE SET status=excluded.status,
        payload_sha256=COALESCE(excluded.payload_sha256, transfers.payload_sha256),
        target_uidvalidity=COALESCE(excluded.target_uidvalidity, transfers.target_uidvalidity),
        target_uid=COALESCE(excluded.target_uid, transfers.target_uid),
        updated_at=excluded.updated_at'''


def make_copy_record(
    source_folder: str, uidvalidity: int, uid: int, target_folder: str, gmail_id: int | None,
) -> tuple[str, int, int, str, int | None]:
    return (source_folder, uidvalidity, uid, target_folder, gmail_id)


def make_state_record(
    source_folder: str, uidvalidity: int, uid: int, target_folder: str,
    status: TransferState, digest: str | None,
    target_uidvalidity: int | None, target_uid: int | None,
) -> tuple[str, int, int, str, TransferState, str | None, int | None, int | None]:
    return (source_folder, uidvalidity, uid, target_folder, status, digest, target_uidvalidity, target_uid)


def _now_iso() -> str:
    """Generate current timestamp in ISO format with timezone."""
    return datetime.now().astimezone().isoformat()


def _build_in_clause(keys: list[tuple]) -> tuple[str, list]:
    """Build SQL IN clause placeholders and flattened parameters for tuple keys.
    
    Returns (placeholders, params) where placeholders is like '(?, ?, ?), (?, ?, ?)'
    and params is the flattened list of all values.
    """
    if not keys:
        return '', []
    width = len(keys[0])
    placeholders = ','.join([f"({', '.join(['?'] * width)})"] * len(keys))
    params = [param for key in keys for param in key]
    return placeholders, params


def _scope_tuple(settings: Settings) -> tuple[str, str, str]:
    """Extract the mailbox-pair scope tuple for database queries."""
    return (settings.source.host.casefold(), settings.source.email.casefold(),
            settings.destination.email.casefold())





class GmailIdSet:
    """Disk-backed set of Gmail message IDs with bounded in-memory cache.
    
    Uses SQLite for storage with an LRU cache in front for frequently accessed IDs.
    This prevents OOM on large mailboxes while maintaining good performance.
    """
    
    def __init__(self, db: sqlite3.Connection, settings: Settings) -> None:
        self.db = db
        self.scope = _scope_tuple(settings)
        self._cache: OrderedDict[int, None] = OrderedDict()
        self._cache_max = 50_000
        self._negative_cache: OrderedDict[int, None] = OrderedDict()
        self._negative_cache_max = 50_000

    def contains_many(self, gmail_ids: list[int]) -> set[int]:
        """Efficiently check multiple Gmail IDs at once, returning the set that exist."""
        valid_ids = [gid for gid in gmail_ids if isinstance(gid, int)]
        if not valid_ids:
            return set()
        cached_results: set[int] = set()
        uncached_ids: list[int] = []
        for gid in valid_ids:
            if gid in self._cache:
                self._cache.move_to_end(gid)
                cached_results.add(gid)
            elif gid in self._negative_cache:
                self._negative_cache.move_to_end(gid)
            else:
                uncached_ids.append(gid)
        if not uncached_ids:
            return cached_results
        for chunk_start in range(0, len(uncached_ids), LEDGER_GMAIL_ID_CHUNK_SIZE):
            chunk = uncached_ids[chunk_start:chunk_start + LEDGER_GMAIL_ID_CHUNK_SIZE]
            placeholders = ','.join('?' * len(chunk))
            rows = self.db.execute(
                f"SELECT gmail_id FROM gmail_message_seen WHERE source_host=? AND source_email=? AND target_email=? AND gmail_id IN ({placeholders})",
                (*self.scope, *[str(gid) for gid in chunk]),
            ).fetchall()
            found_ids = {int(row[0]) for row in rows}
            for gid in found_ids:
                self._cache[gid] = None
                self._cache.move_to_end(gid)
                cached_results.add(gid)
            while len(self._cache) > self._cache_max:
                self._cache.popitem(last=False)
            for gid in chunk:
                if gid not in found_ids:
                    self._negative_cache[gid] = None
                    self._negative_cache.move_to_end(gid)
            while len(self._negative_cache) > self._negative_cache_max:
                self._negative_cache.popitem(last=False)
        return cached_results
    
    def batch_add(self, gmail_ids: list[int]) -> None:
        if not gmail_ids:
            return
        for gid in gmail_ids:
            self._cache[gid] = None
            self._cache.move_to_end(gid)
            self._negative_cache.pop(gid, None)
        while len(self._cache) > self._cache_max:
            self._cache.popitem(last=False)
        rows = [(*self.scope, str(gid)) for gid in gmail_ids]
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO gmail_message_seen (source_host, source_email, target_email, gmail_id) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )
    
    def __eq__(self, other: object) -> bool:
        if isinstance(other, set):
            rows = self.db.execute(
                "SELECT gmail_id FROM gmail_message_seen WHERE source_host=? AND source_email=? AND target_email=?",
                self.scope,
            ).fetchall()
            db_ids = {int(row[0]) for row in rows}
            return db_ids == other
        return NotImplemented


class CopyLedger:
    """Tracks committed copies so rerunning doesn't duplicate completed messages."""

    def __init__(self, path: Path) -> None:
        self.db_path = path
        self.db = secure_sqlite_connect(path)
        journal_mode = self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if journal_mode.lower() != 'wal':
            raise ConfigurationError(
                f"Failed to enable WAL journal mode; journal mode is still {journal_mode!r}. "
                "This may occur if another connection holds the database or the filesystem does not support WAL."
            )
        configure_sqlite_pragmas(self.db, extended=True)
        self.db.execute(f"CREATE TABLE IF NOT EXISTS copied ({COPIED_TABLE_SCHEMA})")
        self.db.execute(f"CREATE TABLE IF NOT EXISTS gmail_message_seen ({GMAIL_MESSAGE_SEEN_SCHEMA})")
        self.db.execute(f"CREATE TABLE IF NOT EXISTS source_trashed ({SOURCE_TRASHED_SCHEMA})")
        self.db.execute(f"CREATE TABLE IF NOT EXISTS source_move_intents ({SOURCE_MOVE_INTENTS_SCHEMA})")
        self.db.execute(f"CREATE TABLE IF NOT EXISTS migration_scopes ({MIGRATION_SCOPES_SCHEMA})")
        self.db.execute(f"CREATE TABLE IF NOT EXISTS transfers ({TRANSFERS_SCHEMA})")
        self.db.execute(f"CREATE TABLE IF NOT EXISTS gmail_imports ({GMAIL_IMPORTS_SCHEMA})")
        self.db.execute("""CREATE INDEX IF NOT EXISTS idx_transfers_status 
            ON transfers(source_host, source_email, target_email, status)""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS idx_copied_uids_lookup
            ON copied(source_host, source_email, target_email, source_folder,
                      source_uidvalidity, target_folder)""")
        self._run_migrations()
        self.db.commit()
        restrict_sqlite_journal_permissions(path)

    def _run_migrations(self) -> None:
        current = self.db.execute("PRAGMA user_version").fetchone()[0]
        if current > LEDGER_SCHEMA_VERSION:
            raise ConfigurationError(
                f"Ledger schema version {current} is newer than supported version {LEDGER_SCHEMA_VERSION}; "
                "upgrade mail_migrator or use a separate ledger"
            )
        if current == 0:
            self.db.execute(f"PRAGMA user_version = {LEDGER_SCHEMA_VERSION}")
            return
        for version in range(current + 1, LEDGER_SCHEMA_VERSION + 1):
            migrator = _SCHEMA_MIGRATIONS.get(version)
            if migrator is None:
                raise ConfigurationError(f"No migration registered for schema version {version}")
            with self.db:
                migrator(self.db)
                self.db.execute(f"PRAGMA user_version = {version}")

    def bind_scope(self, settings: Settings) -> None:
        key = _scope_tuple(settings)
        row = self.db.execute(
            'SELECT target_host, source_provider, target_provider FROM migration_scopes WHERE source_host=? AND source_email=? AND target_email=?', key,
        ).fetchone()
        binding = (settings.destination.host.casefold(), settings.source.provider,
                   settings.destination.provider)
        if row is not None:
            if tuple(row) != binding:
                raise DestinationBindingError('Migration history belongs to a different destination server/provider. Use a separate ledger after manually reconciling previously copied mail.')
            return
        with self.db:
            self.db.execute('INSERT INTO migration_scopes VALUES (?, ?, ?, ?, ?, ?)', (*key, *binding))

    @staticmethod
    def _validate_state_transition(
        old_status: TransferState, new_status: TransferState, folder: str, uid: int,
    ) -> None:
        allowed = VALID_TRANSITIONS.get(old_status, frozenset())
        if new_status not in allowed and new_status != old_status:
            raise LedgerConsistencyError(
                f"Invalid state transition for {folder}:{uid}: "
                f"{old_status.value} -> {new_status.value}"
            )

    def record_upload_state(
        self, settings: Settings, folder: str, uidvalidity: int, uid: int,
        destination: str, status: TransferState, *, digest: str | None = None,
        target_uidvalidity: int | None = None, target_uid: int | None = None,
    ) -> None:
        """Record a single upload state transition (test convenience method).
        
        Production code uses record_upload_state_batch for efficiency.
        This method is retained for test scenarios that need to verify
        individual state transitions.
        """
        status_value = status.value
        existing = self.db.execute(
            '''SELECT status FROM transfers
               WHERE source_host=? AND source_email=? AND target_email=?
               AND source_folder=? AND source_uidvalidity=? AND source_uid=? AND target_folder=?''',
            (*_scope_tuple(settings), folder, uidvalidity, uid, destination),
        ).fetchone()
        if existing is not None:
            self._validate_state_transition(TransferState(existing[0]), status, folder, uid)
        if status_value not in {state.value for state in TransferState}:
            raise LedgerConsistencyError('Invalid transfer state')
        with self.db:
            self.db.execute(TRANSFERS_UPSERT_SQL,
                (*_scope_tuple(settings), folder, uidvalidity, uid, destination,
                 status_value, digest, target_uidvalidity, target_uid,
                 _now_iso()))

    def record_upload_state_batch(
        self, settings: Settings,
        records: list[tuple[str, int, int, str, TransferState, str | None, int | None, int | None]],
    ) -> None:
        """Batch version of record_upload_state() for multiple messages in one transaction.

        Each record is (folder, uidvalidity, uid, destination, status, digest, target_uidvalidity, target_uid).
        State transitions are validated before the batch is committed.
        """
        if not records:
            return
        scope = _scope_tuple(settings)
        now = _now_iso()
        keys = [(folder, uidvalidity, uid, destination)
                for folder, uidvalidity, uid, destination, *_ in records]
        existing_map: dict[tuple, TransferState] = {}
        for chunk_start in range(0, len(keys), LEDGER_TRANSFER_CHUNK_SIZE):
            chunk = keys[chunk_start:chunk_start + LEDGER_TRANSFER_CHUNK_SIZE]
            placeholders, key_params = _build_in_clause(chunk)
            existing_rows = self.db.execute(
                f'''SELECT source_folder, source_uidvalidity, source_uid, target_folder, status
                    FROM transfers
                    WHERE source_host=? AND source_email=? AND target_email=?
                    AND (source_folder, source_uidvalidity, source_uid, target_folder) IN ({placeholders})''',
                (*scope, *key_params),
            ).fetchall()
            for row in existing_rows:
                existing_map[(row[0], row[1], row[2], row[3])] = TransferState(row[4])
        valid_state_values = {state.value for state in TransferState}
        for folder, uidvalidity, uid, destination, status, _digest, _tuv, _tu in records:
            status_value = status.value
            if status_value not in valid_state_values:
                raise LedgerConsistencyError('Invalid transfer state')
            old_status = existing_map.get((folder, uidvalidity, uid, destination))
            if old_status is not None:
                self._validate_state_transition(old_status, status, folder, uid)
            existing_map[(folder, uidvalidity, uid, destination)] = status
        rows = [
            (*scope, folder, uidvalidity, uid, destination,
             status.value, digest, target_uidvalidity, target_uid, now)
            for folder, uidvalidity, uid, destination, status, digest, target_uidvalidity, target_uid in records
        ]
        with self.db:
            self.db.executemany(TRANSFERS_UPSERT_SQL, rows)

    def transfer_states(self, settings: Settings) -> dict[str, int]:
        return {str(status): int(count) for status, count in self.db.execute(
            'SELECT status, count(*) FROM transfers WHERE source_host=? AND source_email=? AND target_email=? GROUP BY status', _scope_tuple(settings))}

    def uncertain_transfers(self, settings: Settings) -> list[tuple[str, int, int, str, str]]:
        """Return only messages needing post-crash remote verification."""
        return [
            (str(folder), int(validity), int(uid), str(destination), str(status))
            for folder, validity, uid, destination, status in self.db.execute(
                """SELECT source_folder, source_uidvalidity, source_uid, target_folder, status
                   FROM transfers WHERE source_host=? AND source_email=? AND target_email=?
                   AND status IN ('uploading', 'acknowledged')
                   ORDER BY source_folder, target_folder, source_uid""",
                _scope_tuple(settings),
            )
        ]

    def invalidate_copy_batch(self, settings: Settings,
                              records: list[tuple[str, int, int, str]]) -> None:
        """Batch version of invalidate_copy() for multiple messages in one transaction.
        
        Each record is (folder, validity, uid, destination).
        """
        if not records:
            return
        scope = _scope_tuple(settings)
        with self.db:
            for chunk in chunks(records, LEDGER_TRANSFER_CHUNK_SIZE):
                placeholders, params = _build_in_clause(list(chunk))
                for table in ('copied', 'transfers'):
                    self.db.execute(
                        f'''DELETE FROM {table} WHERE source_host=? AND source_email=? AND target_email=?
                            AND (source_folder, source_uidvalidity, source_uid, target_folder) IN ({placeholders})''',
                        (*scope, *params),
                    )

    def gmail_import_batch(self, settings: Settings, gmail_ids: list[int | str]) -> dict[str, str | None]:
        """Batch version of gmail_import() for multiple IDs in one query.
        
        Returns a dict mapping gmail_id -> target_gmail_id (or None if not found).
        """
        if not gmail_ids:
            return {}
        scope = _scope_tuple(settings)
        str_ids = [str(gid) for gid in gmail_ids]
        result = {gid: None for gid in str_ids}
        for chunk in chunks(str_ids, LEDGER_GMAIL_ID_CHUNK_SIZE):
            chunk_list = list(chunk)
            placeholders = ','.join(['?'] * len(chunk_list))
            rows = self.db.execute(
                f'''SELECT gmail_id, target_gmail_id FROM gmail_imports
                    WHERE source_host=? AND source_email=? AND target_email=?
                    AND gmail_id IN ({placeholders})''',
                (*scope, *chunk_list),
            ).fetchall()
            for row in rows:
                result[str(row[0])] = str(row[1]) if row[1] is not None else None
        return result

    def record_gmail_import_batch(self, settings: Settings,
                                  records: list[tuple[int | str, int | str]]) -> None:
        """Batch version of record_gmail_import() for multiple imports in one transaction.
        
        Each record is (gmail_id, target_gmail_id).
        """
        if not records:
            return
        scope = _scope_tuple(settings)
        rows = [(*scope, str(gid), str(tgid)) for gid, tgid in records]
        with self.db:
            self.db.executemany('''INSERT INTO gmail_imports VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(source_host, source_email, target_email, gmail_id)
                DO UPDATE SET target_gmail_id=excluded.target_gmail_id''', rows)

    def record_source_move_intent_batch(
        self, settings: Settings,
        records: list[tuple[str, int, int, str, str]],
    ) -> None:
        """Batch version of record_source_move_intent() for multiple messages in one transaction.
        
        Each record is (folder, uidvalidity, uid, destination, fingerprint).
        """
        if not records:
            return
        now = _now_iso()
        scope = _scope_tuple(settings)
        rows = [
            (*scope, folder, uidvalidity, uid,
             destination, fingerprint, now)
            for folder, uidvalidity, uid, destination, fingerprint in records
        ]
        with self.db:
            self.db.executemany(
                """INSERT OR IGNORE INTO source_move_intents VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
    
    def clear_source_move_intent_batch(
        self, settings: Settings,
        records: list[tuple[str, int, int]],
    ) -> None:
        """Remove move intents for specific messages.
        
        Each record is (folder, uidvalidity, uid).
        """
        if not records:
            return
        scope = _scope_tuple(settings)
        with self.db:
            for chunk in chunks(records, LEDGER_TRANSFER_CHUNK_SIZE):
                placeholders, params = _build_in_clause(
                    [(*scope, folder, uidvalidity, uid) for folder, uidvalidity, uid in chunk]
                )
                self.db.execute(
                    f"DELETE FROM source_move_intents WHERE (source_host, source_email, target_email, source_folder, source_uidvalidity, source_uid) IN ({placeholders})",
                    params,
                )

    def record_source_trashed_batch_optimistic(
        self, settings: Settings,
        records: list[tuple[str, int, int, str, str]],
    ) -> None:
        """Record trashed state WITHOUT clearing move intents (for optimistic journaling).
        
        Each record is (folder, uidvalidity, uid, destination, fingerprint).
        Move intents are preserved so they can be cleared after successful MOVE.
        """
        if not records:
            return
        now = _now_iso()
        scope = _scope_tuple(settings)
        trashed_rows = [
            (*scope, folder, uidvalidity, uid,
             destination, fingerprint, now)
            for folder, uidvalidity, uid, destination, fingerprint in records
        ]
        with self.db:
            self.db.executemany(
                """INSERT OR IGNORE INTO source_trashed VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                trashed_rows,
            )
    
    def clear_source_trashed_batch(
        self, settings: Settings,
        records: list[tuple[str, int, int]],
    ) -> None:
        """Remove trashed records for messages whose MOVE failed.
        
        Each record is (folder, uidvalidity, uid).
        """
        if not records:
            return
        scope = _scope_tuple(settings)
        with self.db:
            for chunk in chunks(records, LEDGER_TRANSFER_CHUNK_SIZE):
                keys = [(*scope, folder, uidvalidity, uid) for folder, uidvalidity, uid in chunk]
                placeholders, params = _build_in_clause(keys)
                self.db.execute(
                    f"""DELETE FROM source_trashed WHERE (source_host, source_email, target_email,
                        source_folder, source_uidvalidity, source_uid) IN ({placeholders})""",
                    params,
                )

    def known_source_trash_fingerprints(self, settings: Settings) -> set[str]:
        """Prevent previously MOVE'd originals being recopied out of source Trash."""
        scope = _scope_tuple(settings)
        return {row[0] for row in self.db.execute(
            """SELECT fingerprint FROM source_trashed
               WHERE source_host=? AND source_email=? AND target_email=?
               UNION
               SELECT fingerprint FROM source_move_intents
               WHERE source_host=? AND source_email=? AND target_email=?""",
            (*scope, *scope),
        )}

    def source_trashed_records(
        self, settings: Settings,
    ) -> list[tuple[str, int, int, str, str]]:
        """Return all source_trashed records as (folder, uidvalidity, uid, destination, fingerprint)."""
        scope = _scope_tuple(settings)
        return [
            (row[0], row[1], row[2], row[3], row[4])
            for row in self.db.execute(
                """SELECT source_folder, source_uidvalidity, source_uid,
                          target_folder, fingerprint
                   FROM source_trashed
                   WHERE source_host=? AND source_email=? AND target_email=?""",
                scope,
            )
        ]

    def copied_uids(
        self, settings: Settings, source_folder: str, uidvalidity: int, target_folder: str
    ) -> set[int]:
        cursor = self.db.execute(
            """SELECT source_uid FROM copied
               WHERE source_host=? AND source_email=? AND target_email=? AND source_folder=?
                 AND source_uidvalidity=? AND target_folder=?""",
            (
                *_scope_tuple(settings),
                source_folder,
                uidvalidity,
                target_folder,
            ),
        )
        return {int(row[0]) for row in cursor}

    def record(
        self,
        settings: Settings,
        source_folder: str,
        uidvalidity: int,
        uid: int,
        target_folder: str,
        *,
        gmail_id: int | None = None,
    ) -> None:
        """Atomically acknowledge a successful copy and its provider identity.
        
        Retained for test scenarios. Production code uses record_batch() for efficiency.
        """
        scope = _scope_tuple(settings)
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO copied VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (*scope, source_folder, uidvalidity, uid, target_folder, _now_iso()),
            )
            if gmail_id is not None:
                self.db.execute(
                    """INSERT OR IGNORE INTO gmail_message_seen
                       (source_host, source_email, target_email, gmail_id)
                       VALUES (?, ?, ?, ?)""",
                    (*scope, str(gmail_id)),
                )

    def record_batch(
        self,
        settings: Settings,
        records: list[tuple[str, int, int, str, int | None]],
    ) -> None:
        """Batch version of record() for multiple messages in one transaction.

        Each record is (source_folder, uidvalidity, uid, target_folder, gmail_id).
        """
        if not records:
            return
        now = _now_iso()
        scope = _scope_tuple(settings)
        copied_rows = [
            (*scope, source_folder, uidvalidity, uid, target_folder, now)
            for source_folder, uidvalidity, uid, target_folder, _gmail_id in records
        ]
        gmail_rows = [
            (*scope, str(gmail_id))
            for _sf, _uv, _uid, _tf, gmail_id in records
            if gmail_id is not None
        ]
        with self.db:
            self.db.executemany(
                """INSERT OR IGNORE INTO copied VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                copied_rows,
            )
            if gmail_rows:
                self.db.executemany(
                    """INSERT OR IGNORE INTO gmail_message_seen
                       (source_host, source_email, target_email, gmail_id)
                       VALUES (?, ?, ?, ?)""",
                    gmail_rows,
                )

    def known_gmail_ids(self, settings: Settings) -> GmailIdSet:
        return GmailIdSet(self.db, settings)

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> CopyLedger:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        self.close()

def default_ledger_path(
    config_path: Path, settings: Settings, *, installation_directory: Path
) -> Path:
    profile_name = re.sub(r"[^a-zA-Z0-9_-]", "-", config_path.stem).strip("-") or "mailbox"
    identity = settings.mailbox_pair_identity()
    account_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:ACCOUNT_ID_LENGTH]
    return installation_directory / "state" / f"{profile_name}-{account_id}.sqlite"
