"""SQLite-backed persistent cache for ExistingMailboxIndex signatures."""
from __future__ import annotations

import logging
from pathlib import Path
import sqlite3
import time

from .utils import restrict_sqlite_journal_permissions, secure_sqlite_connect, configure_sqlite_pragmas

logger = logging.getLogger(__name__)


def _unlink_with_retry(path: Path, max_attempts: int = 5) -> None:
    for attempt in range(max_attempts):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if attempt == max_attempts - 1:
                raise
            time.sleep(0.1 * (2 ** attempt))


class IndexStore:
    """Persist destination index signatures between runs.

    Stores per-folder signature data keyed by (destination_host, destination_email, folder,
    uidvalidity). A uidvalidity change invalidates the cached row automatically.
    """

    def __init__(self, path: Path) -> None:
        self.db_path = path
        try:
            self._initialize_db(path)
        except (sqlite3.DatabaseError, OSError) as e:
            logger.warning("Index cache database corrupted, recreating: %s", e)
            try:
                self.db.close()
            except Exception:
                pass
            _unlink_with_retry(path)
            for suffix in ("-wal", "-shm"):
                _unlink_with_retry(Path(str(path) + suffix))
            self._initialize_db(path)

    def _initialize_db(self, path: Path) -> None:
        """Initialize the database connection, schema, and journal permissions."""
        self.db = secure_sqlite_connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        configure_sqlite_pragmas(self.db, extended=True)
        self._migrate_schema()
        self.db.commit()
        restrict_sqlite_journal_permissions(path)

    def _migrate_schema(self) -> None:
        self.db.execute("""CREATE TABLE IF NOT EXISTS index_cache (
            destination_host TEXT NOT NULL,
            destination_email TEXT NOT NULL,
            folder TEXT NOT NULL,
            uidvalidity INTEGER NOT NULL,
            highest_uid INTEGER NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (destination_host, destination_email, folder)
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS index_signatures (
            destination_host TEXT NOT NULL,
            destination_email TEXT NOT NULL,
            folder TEXT NOT NULL,
            uid INTEGER NOT NULL,
            message_id TEXT NOT NULL,
            sender TEXT NOT NULL,
            utc_date TEXT NOT NULL,
            subject TEXT NOT NULL,
            PRIMARY KEY (destination_host, destination_email, folder, uid),
            FOREIGN KEY (destination_host, destination_email, folder)
                REFERENCES index_cache(destination_host, destination_email, folder)
                ON DELETE CASCADE
        )""")

    def load(
        self,
        destination_host: str,
        destination_email: str,
        folder: str,
        uidvalidity: int,
    ) -> tuple[int, dict[int, tuple[str, str, str, str]]] | None:
        """Load cached signatures for a folder if uidvalidity matches.

        Returns (highest_uid, {uid: signature_tuple}) or None if no valid cache exists.
        """
        row = self.db.execute(
            "SELECT uidvalidity, highest_uid FROM index_cache "
            "WHERE destination_host = ? AND destination_email = ? AND folder = ?",
            (destination_host, destination_email, folder),
        ).fetchone()
        if row is None:
            return None
        cached_validity, highest_uid = row
        if cached_validity != uidvalidity:
            self.invalidate(destination_host, destination_email, folder)
            return None
        signatures: dict[int, tuple[str, str, str, str]] = {}
        cursor = self.db.execute(
            "SELECT uid, message_id, sender, utc_date, subject FROM index_signatures "
            "WHERE destination_host = ? AND destination_email = ? AND folder = ?",
            (destination_host, destination_email, folder),
        )
        for uid, message_id, sender, utc_date, subject in cursor:
            signatures[uid] = (message_id, sender, utc_date, subject)
        return highest_uid, signatures

    def save(
        self,
        destination_host: str,
        destination_email: str,
        folder: str,
        uidvalidity: int,
        highest_uid: int,
        signatures: dict[int, tuple[str, str, str, str]],
    ) -> None:
        """Persist signatures for a folder using diff-based updates.

        For incremental updates (< 50% changed), uses efficient diff-based approach.
        For large changes (>= 50% changed), falls back to DELETE-all + INSERT-all
        to avoid the overhead of loading and comparing all existing signatures.
        """
        from datetime import UTC, datetime
        now = datetime.now(UTC).isoformat()
        self.db.execute(
            "INSERT OR REPLACE INTO index_cache "
            "(destination_host, destination_email, folder, uidvalidity, highest_uid, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (destination_host, destination_email, folder, uidvalidity, highest_uid, now),
        )
        existing_count = self._count_signatures(destination_host, destination_email, folder)
        new_count = len(signatures)
        if existing_count > 0 and (abs(new_count - existing_count) / max(existing_count, 1)) >= 0.5:
            self.db.execute(
                "DELETE FROM index_signatures "
                "WHERE destination_host = ? AND destination_email = ? AND folder = ?",
                (destination_host, destination_email, folder),
            )
            rows = [
                (destination_host, destination_email, folder, uid, *sig)
                for uid, sig in signatures.items()
            ]
            if rows:
                self.db.executemany(
                    "INSERT OR REPLACE INTO index_signatures "
                    "(destination_host, destination_email, folder, uid, message_id, sender, utc_date, subject) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
        else:
            existing = self._load_signatures(destination_host, destination_email, folder)
            new_uids = set(signatures.keys())
            existing_uids = set(existing.keys())
            uids_to_delete = existing_uids - new_uids
            uids_to_insert = new_uids - existing_uids
            uids_to_update = {
                uid for uid in new_uids & existing_uids
                if signatures[uid] != existing[uid]
            }
            if uids_to_delete:
                self.db.executemany(
                    "DELETE FROM index_signatures "
                    "WHERE destination_host = ? AND destination_email = ? AND folder = ? AND uid = ?",
                    [
                        (destination_host, destination_email, folder, uid)
                        for uid in uids_to_delete
                    ],
                )
            uids_to_write = uids_to_insert | uids_to_update
            if uids_to_write:
                rows = [
                    (destination_host, destination_email, folder, uid, *signatures[uid])
                    for uid in uids_to_write
                ]
                self.db.executemany(
                    "INSERT OR REPLACE INTO index_signatures "
                    "(destination_host, destination_email, folder, uid, message_id, sender, utc_date, subject) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
        self.db.commit()

    def _count_signatures(
        self,
        destination_host: str,
        destination_email: str,
        folder: str,
    ) -> int:
        """Count existing signatures for a folder."""
        cursor = self.db.execute(
            "SELECT COUNT(*) FROM index_signatures "
            "WHERE destination_host = ? AND destination_email = ? AND folder = ?",
            (destination_host, destination_email, folder),
        )
        return cursor.fetchone()[0]

    def _load_signatures(
        self,
        destination_host: str,
        destination_email: str,
        folder: str,
    ) -> dict[int, tuple[str, str, str, str]]:
        """Load existing signatures for diff comparison."""
        cursor = self.db.execute(
            "SELECT uid, message_id, sender, utc_date, subject FROM index_signatures "
            "WHERE destination_host = ? AND destination_email = ? AND folder = ?",
            (destination_host, destination_email, folder),
        )
        return {uid: (message_id, sender, utc_date, subject) for uid, message_id, sender, utc_date, subject in cursor}

    def invalidate(self, destination_host: str, destination_email: str, folder: str) -> None:
        """Remove cached data for a specific folder."""
        self.db.execute(
            "DELETE FROM index_cache WHERE destination_host = ? AND destination_email = ? AND folder = ?",
            (destination_host, destination_email, folder),
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> IndexStore:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        self.close()
