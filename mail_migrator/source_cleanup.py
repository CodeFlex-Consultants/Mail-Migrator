"""Opt-in, recoverable source cleanup after independently verified IMAP migration.

There is deliberately no fallback to STORE \\Deleted + EXPUNGE. The RFC 6851
MOVE extension is required so that another client's deleted messages cannot
be accidentally expunged.
"""
from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from imapclient import IMAPClient

from .config import Settings
from .folders import (
    SOURCE_TRASH_NAMES,
    normalise_flag, supports_move, verify_uidvalidity,
    is_noselect_folder, extract_delimiter,
    iter_migratable_folders, open_source_folder,
)
from .identity import ExistingMailboxIndex, extract_response_bytes, message_fingerprint, compute_fingerprint, get_or_cache_index
from .ledger import CopyLedger
from .providers import source_policy
from .progress import ConsoleProgress
from .utils import chunks
from .constants import UPLOAD_VERIFY_BATCH, MAX_CACHED_FOLDER_INDICES, IMAP_FLAG_TRASH, GMAIL_IMAP_HOST
from .types import Provider
from .exceptions import (
    ConfigurationError,
    FolderMappingError,
    ImapOperationError,
)
from .identity import FULL_MESSAGE_PEEK
from .batch_helpers import VerifiedMessageBatch

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CleanupResult:
    moved_to_trash: int = 0
    unverified: int = 0
    not_recorded: int = 0


def find_source_trash(folders: list[tuple[Any, Any, str]]) -> str:
    """Require an existing, unambiguous destination Trash; never create one."""
    special_use = [
        name for flags, _delimiter, name in folders
        if any(normalise_flag(flag).lower() == IMAP_FLAG_TRASH for flag in flags)
        and not is_noselect_folder(flags)
    ]
    if len(special_use) == 1:
        return special_use[0]
    if len(special_use) > 1:
        raise FolderMappingError("More than one source folder advertises \\Trash; cleanup disabled")

    candidates = [
        name for flags, _delimiter, name in folders
        if name.casefold() in SOURCE_TRASH_NAMES
        and not is_noselect_folder(flags)
    ]
    if len(candidates) != 1:
        raise FolderMappingError(
            "Could not uniquely identify an existing source Trash folder. "
            "No source messages will be deleted."
        )
    return candidates[0]


def preflight_source_cleanup(settings: Settings, source: IMAPClient) -> str:
    """Fail before copying if cleanup cannot be performed safely."""
    if settings.source.provider == Provider.GMAIL or settings.source.host.casefold() == GMAIL_IMAP_HOST:
        raise ConfigurationError(
            "Automatic source deletion is disabled for Gmail: Gmail IMAP folders "
            "are overlapping labels, so moving a message could remove it before "
            "all its labels have been verified. Use copy-only for Gmail sources."
        )
    if not supports_move(source):
        raise ConfigurationError(
            "Source IMAP server does not advertise MOVE. To avoid unsafe "
            "EXPUNGE behaviour, automatic deletion is unavailable for this account."
        )
    trash = find_source_trash(source.list_folders())
    print(f"Source cleanup preflight passed. Verified messages will MOVE to {trash!r}.")
    return trash


def reconcile_source_trashed(
    settings: Settings,
    ledger: CopyLedger,
    source: IMAPClient,
    *,
    trash_folder: str,
) -> int:
    """Clear source_trashed records for messages still in their original folder.

    After a crash between optimistic journal write and MOVE, the journal may
    record messages as "trashed" while they remain in the source Inbox. This
    reconciliation verifies each recorded UID against the actual source mailbox
    and clears records where the message was not actually moved.

    Returns the number of stale records cleared.
    """
    records = ledger.source_trashed_records(settings)
    if not records:
        return 0
    by_folder: dict[str, list[tuple[int, int, str, str]]] = {}
    for folder, uidvalidity, uid, destination, fingerprint in records:
        by_folder.setdefault(folder, []).append((uidvalidity, uid, destination, fingerprint))
    cleared = 0
    for folder, folder_records in by_folder.items():
        try:
            validity, uids = open_source_folder(source, folder)
        except Exception as exc:
            logger.warning("Could not open source folder %r for reconciliation: %s", folder, exc)
            continue
        uid_set = set(uids)
        stale = [
            (folder, v, u)
            for v, u, _dest, _fp in folder_records
            if v == validity and u in uid_set
        ]
        if stale:
            ledger.clear_source_trashed_batch(settings, stale)
            cleared += len(stale)
            logger.info(
                "Cleared %d stale source_trashed record(s) in %r "
                "(messages still in source folder after crash)",
                len(stale), folder,
            )
    return cleared


def cleanup_verified_source(
    settings: Settings,
    ledger: CopyLedger,
    source: IMAPClient,
    target: IMAPClient,
    *,
    trash_folder: str,
    progress: ConsoleProgress | None = None,
    index_store: Any | None = None,
) -> CleanupResult:
    """MOVE only journalled messages with a proven matching *remote* destination copy.

    Source UIDs and UIDVALIDITY are rechecked under a writable SELECT before
    every MOVE. This pass runs only after the whole copy stage finishes.
    Messages with missing/ambiguous identities or altered destination payloads
    remain in the source instead of being deleted.

    Note: Message bodies are fetched twice from the source IMAP server — once
    under readonly=True for destination verification, and again under readonly=False
    to confirm the message hasn't changed before MOVE. This double-fetch is a
    deliberate safety tradeoff to ensure the message content is unchanged between
    the verification and the MOVE operation. For large mailboxes, this approximately
    doubles the IMAP traffic volume.
    """
    policy = source_policy(settings.source.provider)
    dest_folders = target.list_folders()
    delimiter = extract_delimiter(dest_folders)
    from .types import IndexContext
    index_context = IndexContext.from_settings(settings, index_store)

    reconciled = reconcile_source_trashed(settings, ledger, source, trash_folder=trash_folder)
    if reconciled:
        print(f"  Reconciled {reconciled} stale source_trashed record(s) from previous crash")

    moved = 0
    unverified = 0
    not_recorded = 0
    cached_indices: OrderedDict[str, ExistingMailboxIndex] = OrderedDict()
    for folder, destination, folder_info in iter_migratable_folders(
        source, dest_folders, delimiter, policy,
        target_provider=settings.destination.provider,
        gmail_all_mail=settings.gmail_all_mail,
        trash_folder=trash_folder,
    ):
        _flags, _source_delimiter, folder = folder_info
        validity, uids = open_source_folder(source, folder)
        recorded = ledger.copied_uids(settings, folder, validity, destination)
        candidates = [uid for uid in uids if uid in recorded]
        not_recorded += len(uids) - len(candidates)
        if not candidates:
            if progress is not None:
                progress.cleanup_batch(folder, scanned=0, total=0, moved=0, unverified=0)
            continue

        folder_moved = folder_unverified = 0
        index = get_or_cache_index(
            cached_indices, destination, target, MAX_CACHED_FOLDER_INDICES,
            index_context=index_context,
        )
        print(f"  Verifying {len(candidates)} source messages in {folder!r} before moving to Trash")
        scanned = 0
        writable_opened = False
        try:
            for batch in chunks(candidates, UPLOAD_VERIFY_BATCH):
                safe_to_move: list[tuple[int, tuple[tuple[str, str, str, str], bytes]]] = []
                for uid, _message, fingerprint in VerifiedMessageBatch(source, folder, batch, index):
                    if fingerprint[0] is None or not index.contains_remote(*fingerprint):
                        unverified += 1
                        folder_unverified += 1
                    else:
                        safe_to_move.append((uid, fingerprint))
                scanned += len(batch)
                if not safe_to_move:
                    if progress is not None:
                        progress.cleanup_batch(folder, scanned=scanned, total=len(candidates),
                                               moved=folder_moved, unverified=folder_unverified)
                    continue

                if not writable_opened:
                    writable = source.select_folder(folder, readonly=False)
                    verify_uidvalidity(writable, folder, validity)
                    writable_opened = True
                move_intents: list[tuple[int, str, str]] = []
                uids_to_fetch = [uid for uid, _fp in safe_to_move]
                fresh_fetched = source.fetch(uids_to_fetch, [FULL_MESSAGE_PEEK])
                for uid, expected_fingerprint in safe_to_move:
                    if uid not in fresh_fetched:
                        unverified += 1
                        folder_unverified += 1
                        continue
                    fresh_message = extract_response_bytes(fresh_fetched[uid], header_only=False)
                    fresh_fp = compute_fingerprint(fresh_message)
                    if fresh_fp != expected_fingerprint:
                        unverified += 1
                        folder_unverified += 1
                        continue
                    signature, digest = fresh_fp
                    original_fingerprint = message_fingerprint(fresh_message, digest, precomputed_signature=signature)
                    if original_fingerprint is None:
                        raise ImapOperationError(f"Cannot compute fingerprint for UID {uid} in {folder}")
                    move_intents.append((uid, destination, original_fingerprint))
                if move_intents:
                    ledger.record_source_move_intent_batch(
                        settings,
                        [(folder, validity, uid, dest, fp) for uid, dest, fp in move_intents],
                    )
                    uids_to_move = [uid for uid, _dest, _fp in move_intents]
                    try:
                        ledger.record_source_trashed_batch_optimistic(
                            settings,
                            [(folder, validity, uid, dest, fp) for uid, dest, fp in move_intents],
                        )
                    except Exception:
                        logger.error(
                            "Failed to record trashed state for %d message(s) in %r; "
                            "clearing move intents and aborting MOVE",
                            len(move_intents), folder,
                        )
                        try:
                            ledger.clear_source_move_intent_batch(
                                settings,
                                [(folder, validity, uid) for uid, _dest, _fp in move_intents],
                            )
                        except Exception as cleanup_error:
                            logger.error("Failed to clear move intents: %s", cleanup_error)
                        raise
                    try:
                        source.move(uids_to_move, trash_folder)
                    except Exception:
                        logger.error(
                            "MOVE failed for %d message(s) in %r after recording trashed state; "
                            "clearing trashed records to prevent inconsistency",
                            len(move_intents), folder,
                        )
                        try:
                            ledger.clear_source_trashed_batch(
                                settings,
                                [(folder, validity, uid) for uid, _dest, _fp in move_intents],
                            )
                        except Exception as cleanup_error:
                            logger.error("Failed to clear trashed records: %s", cleanup_error)
                        raise
                    ledger.clear_source_move_intent_batch(
                        settings,
                        [(folder, validity, uid) for uid, _dest, _fp in move_intents],
                    )
                    moved += len(move_intents)
                    folder_moved += len(move_intents)
                if progress is not None:
                    progress.cleanup_batch(folder, scanned=scanned, total=len(candidates),
                                           moved=folder_moved, unverified=folder_unverified)
        finally:
            if writable_opened:
                source.select_folder(folder, readonly=True)

    return CleanupResult(moved_to_trash=moved, unverified=unverified, not_recorded=not_recorded)
