"""Copy-only migration orchestration."""
from __future__ import annotations
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
import time
from typing import Any
from imapclient import IMAPClient
from .config import Settings
from .ledger import CopyLedger, GmailIdSet, make_copy_record, make_state_record
from .imap import ParallelUploader
from .folders import (
    native_folder_for_source,
    ensure_folder, transferable_flags, is_source_trash_folder,
    extract_delimiter,
    advertises_capability, open_source_folder,
    iter_migratable_folders,
    select_outlook_folder,
)
from .identity import ExistingMailboxIndex, get_or_cache_index, message_signature, message_payload_digest, message_fingerprint
from .providers import source_policy
from .progress import ConsoleProgress
from .execution import AdaptiveBatchSizer
from .constants import (
    MAX_MULTIAPPEND_MESSAGES, MAX_MULTIAPPEND_BYTES, BYTES_PER_MIB,
    VERIFICATION_RETRY_DELAYS, MAX_CACHED_FOLDER_INDICES,
    PROGRESS_REPORT_INTERVAL, IMAP_FETCH_RFC822, IMAP_FETCH_FLAGS, IMAP_FETCH_INTERNALDATE,
    IMAP_RESPONSE_RFC822, IMAP_RESPONSE_FLAGS, IMAP_RESPONSE_INTERNALDATE,
    IMAP_CAPABILITY_MULTIAPPEND, DIVISION_EPSILON, INITIAL_BATCH_SIZE,
    INDEX_REFRESH_MIN_INTERVAL,
)
from .types import TransferState
from .exceptions import (
    ProviderError,
    TransferError,
    UploadError,
    VerificationError,
)
from .utils import retry_until_clear


@dataclass(slots=True)
class _FolderCounters:
    transferred: int = 0
    previously_copied: int = 0
    already_present: int = 0
    source_duplicates: int = 0
    transferred_bytes: int = 0


def supports_multiappend(client: IMAPClient) -> bool:
    """Only use MULTIAPPEND if the target explicitly advertises RFC 3502."""
    return advertises_capability(client, IMAP_CAPABILITY_MULTIAPPEND)

def multiappend_groups(
    jobs: list[tuple[int, bytes, tuple[bytes, ...], datetime | None]],
) -> Iterable[list[tuple[int, bytes, tuple[bytes, ...], datetime | None]]]:
    """Bound multiappend commands by message count and total raw payload size."""
    group: list[tuple[int, bytes, tuple[bytes, ...], datetime | None]] = []
    total_bytes = 0
    for job in jobs:
        size = len(job[1])
        if group and (
            len(group) >= MAX_MULTIAPPEND_MESSAGES
            or total_bytes + size > MAX_MULTIAPPEND_BYTES
        ):
            yield group
            group = []
            total_bytes = 0
        group.append(job)
        total_bytes += size
    if group:
        yield group


def _prepare_migration_context(
    settings: Settings,
    ledger: CopyLedger,
    target: IMAPClient,
) -> tuple[Any, set[int], set[bytes], list, str, set[str]]:
    ledger.bind_scope(settings)
    policy = source_policy(settings.source.provider)
    known_gmail_ids = ledger.known_gmail_ids(settings) if policy.has_stable_cross_folder_id else set()
    previously_trashed = ledger.known_source_trash_fingerprints(settings)
    target_folders = target.list_folders()
    target_delimiter = extract_delimiter(target_folders)
    known_target_folders = {name.casefold() for _flags, _delimiter, name in target_folders}
    return policy, known_gmail_ids, previously_trashed, target_folders, target_delimiter, known_target_folders


def _record_already_present(
    uid: int,
    source_folder: str,
    uidvalidity: int,
    destination: str,
    message: bytes,
    gmail_id: int | None,
    *,
    is_source_duplicate: bool,
    record_batch_items: list,
    upload_state_batch_items: list,
    counters: _FolderCounters,
    digest: bytes | None = None,
    gmail_ids_to_record: list[int] | None = None,
) -> None:
    if digest is None:
        digest = message_payload_digest(message)
    record_batch_items.append(make_copy_record(source_folder, uidvalidity, uid, destination, gmail_id))
    upload_state_batch_items.append(make_state_record(
        source_folder, uidvalidity, uid, destination,
        TransferState.VERIFIED, digest.hex(), None, None))
    if is_source_duplicate:
        counters.source_duplicates += 1
    else:
        counters.already_present += 1
        if gmail_ids_to_record is not None and gmail_id is not None:
            gmail_ids_to_record.append(gmail_id)


def _compute_batch_identities(
    batch: list[int],
    batch_messages: dict[int, dict[bytes, Any]],
    *,
    source_folder: str,
    uidvalidity: int,
    destination: str,
    policy: Any,
    index: ExistingMailboxIndex | None,
    is_gmail_all: bool,
    is_source_trash: bool,
    known_gmail_ids: GmailIdSet,
    previously_trashed: set[bytes],
    ledger: CopyLedger,
    settings: Settings,
    counters: _FolderCounters,
    precomputed_signatures: dict[bytes, tuple[str, str, str, str]] | None = None,
) -> tuple[
    list[tuple[int, bytes, tuple[bytes, ...], datetime | None]],
    dict[int, list[int]],
    dict[int, tuple[tuple[str, str, str, str] | None, bytes | None]],
    dict[int, int],
]:
    """Compute message identities for deduplication and build upload jobs.

    Examines each message in the batch, detects source duplicates (trash fingerprints,
    known Gmail IDs, already-present destination content, intra-batch aliases), and
    returns the subset that still needs uploading along with the identity metadata
    needed to verify and record each upload.

    Returns:
        Tuple of (jobs, aliases, identities, gmail_ids) where jobs are the messages
        to upload, aliases map primary UIDs to their duplicate UIDs, identities map
        UIDs to (signature, digest) pairs, and gmail_ids map UIDs to stable IDs.
    """
    jobs: list[tuple[int, bytes, tuple[bytes, ...], datetime | None]] = []
    aliases: dict[int, list[int]] = {}
    grouped: dict[tuple[tuple[str, str, str, str], bytes], int] = {}
    identities: dict[int, tuple[tuple[str, str, str, str] | None, bytes | None]] = {}
    gmail_ids: dict[int, int] = {}
    record_batch_items: list[tuple[str, int, int, str, int | None]] = []
    upload_state_batch_items: list[tuple[str, int, int, str, TransferState, str | None, int | None, int | None]] = []
    gmail_ids_to_record: list[int] = []
    stable_id_cache: dict[int, int] = {}
    known_gmail_id_set: set[int] = set()
    if is_gmail_all and policy.has_stable_cross_folder_id:
        stable_ids_to_prefetch = []
        for uid in batch:
            message_info = batch_messages.get(uid)
            if message_info and IMAP_RESPONSE_RFC822 in message_info:
                stable_id = policy.stable_message_id(message_info)
                if stable_id is not None:
                    stable_ids_to_prefetch.append(stable_id)
                    stable_id_cache[uid] = stable_id
        if stable_ids_to_prefetch:
            known_gmail_id_set = known_gmail_ids.contains_many(stable_ids_to_prefetch)
    for uid in batch:
        message_info = batch_messages.get(uid)
        if message_info is None or IMAP_RESPONSE_RFC822 not in message_info:
            raise TransferError(f"Could not fetch source UID {uid} in {source_folder}")
        message = message_info[IMAP_RESPONSE_RFC822]
        if is_source_trash and message_fingerprint(message) in previously_trashed:
            counters.source_duplicates += 1
            continue
        if policy.has_stable_cross_folder_id:
            stable_id = stable_id_cache.get(uid)
            if stable_id is None:
                stable_id = policy.stable_message_id(message_info)
            if stable_id is None:
                raise ProviderError(f"Provider failed to return X-GM-MSGID for UID {uid} in {source_folder}")
            gmail_ids[uid] = stable_id
            if is_gmail_all and stable_id in known_gmail_id_set:
                _record_already_present(
                    uid, source_folder, uidvalidity, destination, message, gmail_ids.get(uid),
                    is_source_duplicate=True,
                    record_batch_items=record_batch_items,
                    upload_state_batch_items=upload_state_batch_items,
                    counters=counters,
                    gmail_ids_to_record=gmail_ids_to_record,
                )
                continue
        signature = (precomputed_signatures.get(message) if precomputed_signatures is not None
                     else message_signature(message)) if index is not None else None
        digest = None
        if index is not None and signature is not None:
            if index.has_signature(signature):
                digest = message_payload_digest(message)
                if index.contains(signature, digest):
                    _record_already_present(
                        uid, source_folder, uidvalidity, destination, message, gmail_ids.get(uid),
                        is_source_duplicate=False,
                        record_batch_items=record_batch_items,
                        upload_state_batch_items=upload_state_batch_items,
                        counters=counters,
                        digest=digest,
                        gmail_ids_to_record=gmail_ids_to_record,
                    )
                    identities[uid] = (signature, digest)
                    continue
            else:
                digest = message_payload_digest(message)
        identities[uid] = (signature, digest)
        if index is not None and signature is not None and digest is not None:
            group_key = (signature, digest)
            if group_key in grouped:
                aliases.setdefault(grouped[group_key], []).append(uid)
                continue
            grouped[group_key] = uid
        jobs.append((
            uid,
            message,
            transferable_flags(message_info.get(IMAP_RESPONSE_FLAGS, ())),
            message_info.get(IMAP_RESPONSE_INTERNALDATE),
        ))
    ledger.record_batch(settings, record_batch_items)
    ledger.record_upload_state_batch(settings, upload_state_batch_items)
    if gmail_ids_to_record:
        known_gmail_ids.batch_add(gmail_ids_to_record)
    return jobs, aliases, identities, gmail_ids


def _record_success(
    uid: int,
    message_size: int,
    receipt: object,
    *,
    source_folder: str,
    uidvalidity: int,
    destination: str,
    gmail_ids: dict[int, int],
    identities: dict[int, tuple[tuple[str, str, str, str] | None, bytes | None]],
    index: ExistingMailboxIndex | None,
    aliases: dict[int, list[int]],
    counters: _FolderCounters,
    started_at: float,
    progress: ConsoleProgress | None,
    copied_records: list[tuple[str, int, int, str, int | None]],
    state_records: list[tuple[str, int, int, str, TransferState, str | None, int | None, int | None]],
    gmail_ids_to_record: list[int] | None = None,
) -> None:
    """Record a successful upload to the ledger and update counters.

    Persists the upload record with ACKNOWLEDGED state, registers the message
    identity in the destination index for subsequent dedup, records aliases
    (intra-batch duplicates) as source duplicates, and increments transfer
    counters. Optionally emits a progress line every PROGRESS_REPORT_INTERVAL messages.
    
    If copied_records and state_records are provided, accumulates records for
    batch writing instead of writing immediately.
    """
    signature, digest = identities[uid]
    target_validity = target_uid = None
    if (isinstance(receipt, tuple) and len(receipt) == 2
            and all(isinstance(value, int) for value in receipt)):
        target_validity, target_uid = receipt
    
    def _append_one_record(record_uid: int) -> None:
        copied_records.append(make_copy_record(source_folder, uidvalidity, record_uid, destination, gmail_ids.get(record_uid)))
        state_records.append(make_state_record(
            source_folder, uidvalidity, record_uid, destination, TransferState.ACKNOWLEDGED,
            digest.hex() if digest else None, target_validity, target_uid))
        if record_uid in gmail_ids and gmail_ids_to_record is not None:
            gmail_ids_to_record.append(gmail_ids[record_uid])
    
    _append_one_record(uid)
    if index is not None:
        index.note_uploaded(signature, digest)
        if target_uid is not None and target_validity is not None:
            index.register_uploaded_uid(signature, digest, target_uid)
    for duplicate_uid in aliases.get(uid, []):
        _append_one_record(duplicate_uid)
        counters.source_duplicates += 1
    counters.transferred += 1
    counters.transferred_bytes += message_size
    if progress is not None and counters.transferred % PROGRESS_REPORT_INTERVAL == 0:
        elapsed = max(time.monotonic() - started_at, DIVISION_EPSILON)
        print(
            f"  Copied {counters.transferred} messages "
            f"({counters.transferred_bytes / BYTES_PER_MIB:.1f} MiB, "
            f"{counters.transferred / elapsed:.1f} msg/s, "
            f"{counters.transferred_bytes / BYTES_PER_MIB / elapsed:.2f} MiB/s)"
        )


def _dispatch_uploads(
    jobs: list[tuple[int, bytes, tuple[bytes, ...], datetime | None]],
    target: IMAPClient,
    destination: str,
    use_multiappend: bool,
    uploader: ParallelUploader | None,
    on_success: Callable[[int, int, object], None],
) -> None:
    """Upload messages to the destination using the selected strategy.

    Chooses among three upload strategies: MULTIAPPEND (RFC 3502 batched
    APPEND for capable servers), parallel (concurrent uploads via
    ParallelUploader), or sequential (one APPEND at a time). Invokes
    on_success for each successfully uploaded message.
    """
    if use_multiappend:
        for group in multiappend_groups(jobs):
            receipt = None
            if len(group) == 1:
                uid, message, flags, message_date = group[0]
                receipt = target.append(destination, message, flags=flags, msg_time=message_date)
            else:
                entries: list[dict[str, Any]] = []
                for _uid, message, flags, message_date in group:
                    entry: dict[str, Any] = {"msg": message, "flags": flags}
                    if message_date is not None:
                        entry["date"] = message_date
                    entries.append(entry)
                receipt = target.multiappend(destination, entries)
            if len(group) == 1:
                uid, message, _flags, _date = group[0]
                on_success(uid, len(message), receipt)
            else:
                receipt_list = receipt if isinstance(receipt, (list, tuple)) else None
                for idx, (uid, message, _flags, _date) in enumerate(group):
                    msg_receipt = receipt_list[idx] if receipt_list is not None and idx < len(receipt_list) else None
                    on_success(uid, len(message), msg_receipt)
    elif uploader is not None:
        first_error: Exception | None = None
        for uid, message_size, receipt, error in uploader.upload_batch(destination, jobs):
            if error is not None:
                if first_error is None:
                    first_error = error
            else:
                on_success(uid, message_size, receipt)
        if first_error is not None:
            raise UploadError(
                "One or more destination uploads failed; "
                "successful uploads remain in UPLOADING state and will be reconciled on the next run. "
                "The next run will check destination contents before retrying."
            ) from first_error
    else:
        for uid, message, flags, message_date in jobs:
            receipt = target.append(destination, message, flags=flags, msg_time=message_date)
            on_success(uid, len(message), receipt)


def _verify_uploads(
    jobs: list[tuple[int, bytes, tuple[bytes, ...], datetime | None]],
    identities: dict[int, tuple[tuple[str, str, str, str] | None, bytes | None]],
    index: ExistingMailboxIndex | None,
    settings: Settings,
    ledger: CopyLedger,
    source_folder: str,
    uidvalidity: int,
    destination: str,
    aliases: dict[int, list[int]],
) -> None:
    """Independently verify uploaded messages exist on the destination.

    APPEND success alone does not guarantee a durable copy — the server may
    accept the data but lose it before it is committed to storage. This
    function fetches each uploaded message from the destination by content
    digest, retries on a backoff schedule, and promotes the ledger state
    from ACKNOWLEDGED to VERIFIED only after the remote content is confirmed.
    """
    if index is None or not jobs:
        return
    index.refresh_new_messages(min_interval=INDEX_REFRESH_MIN_INTERVAL)
    messages_for_batch = [(uid, message, identities[uid][1], identities[uid][0])
                          for uid, message, *_rest in jobs]

    def _check_unverified() -> list[int]:
        matches = index.find_best_matches_batch(messages_for_batch, refresh=False)
        return [uid for uid, remote_uid in matches.items() if remote_uid is None]

    def _before_retry() -> None:
        index.refresh_new_messages(min_interval=0.0)

    unverified = retry_until_clear(_check_unverified, VERIFICATION_RETRY_DELAYS, before_retry=_before_retry)
    matches = index.find_best_matches_batch(messages_for_batch, refresh=False)
    jobs_by_uid = {uid: message for uid, message, *_rest in jobs}
    verified_states: list[tuple[str, int, int, str, TransferState, str | None, int | None, int | None]] = []
    for uid, _signature, digest in ((uid, *identities[uid]) for uid, *_rest in jobs):
        remote_uid = matches.get(uid)
        if remote_uid is None:
            continue
        raw = jobs_by_uid[uid]
        digest_hex = (digest if digest is not None else message_payload_digest(raw)).hex()
        verified_states.append(make_state_record(
            source_folder, uidvalidity, uid, destination,
            TransferState.VERIFIED, digest_hex, None, remote_uid))
        for duplicate_uid in aliases.get(uid, []):
            verified_states.append(make_state_record(
                source_folder, uidvalidity, duplicate_uid, destination,
                TransferState.VERIFIED, digest_hex, None, remote_uid))
    if verified_states:
        ledger.record_upload_state_batch(settings, verified_states)
    if unverified:
        raise VerificationError(
            f'{len(unverified)} uploaded messages in {destination!r} are not yet '
            'independently verified on the destination. The source is safe; '
            'run --verify and --repair-missing if needed.'
        )


def _process_folder(
    settings: Settings,
    ledger: CopyLedger,
    source: IMAPClient,
    target: IMAPClient,
    folder_info: tuple,
    *,
    policy: Any,
    known_gmail_ids: GmailIdSet,
    previously_trashed: set[bytes],
    target_folders: list,
    target_delimiter: str,
    known_target_folders: set[str],
    counters: _FolderCounters,
    started_at: float,
    limit: int | None,
    progress: ConsoleProgress | None,
    uploader: ParallelUploader | None,
    use_multiappend: bool,
    destination_index_cache: OrderedDict[str, ExistingMailboxIndex] | None = None,
    index_store: Any | None = None,
) -> tuple[bool, bool]:
    """Process one source folder: map, deduplicate, upload, and verify.

    Resolves the destination folder name, ensures it exists, fetches source
    messages in adaptive batches, computes identities for deduplication,
    dispatches uploads, and verifies each upload against destination content.

    Returns:
        Tuple of (limit_reached, limit_with_uploads) indicating whether the
        --limit cap was hit and whether any messages were transferred before it.
    """
    source_flags, source_delimiter, source_folder = folder_info
    if policy.should_skip(folder_info, include_all_mail=settings.gmail_all_mail):
        if progress is not None:
            progress.folder_skipped(source_folder, "provider virtual/excluded view")
        else:
            print(f"Skipping provider virtual/excluded folder: {source_folder}")
        return False, False
    is_gmail_all = policy.has_stable_cross_folder_id and policy.is_aggregate_folder(folder_info)
    is_source_trash = is_source_trash_folder(source_folder, source_flags)
    destination = native_folder_for_source(
        source_folder, source_delimiter, source_flags, target_folders, target_delimiter,
        target_provider=settings.destination.provider,
    )
    if progress is None:
        print(f"\nPreparing folder {source_folder!r} -> {destination!r}", flush=True)
    ensure_folder(target, destination, target_delimiter, known_target_folders)
    uidvalidity, uids = open_source_folder(source, source_folder)
    done = ledger.copied_uids(settings, source_folder, uidvalidity, destination)
    pending = [uid for uid in uids if uid not in done]
    already_done = done.intersection(uids)
    counters.previously_copied += len(already_done)
    if progress is not None:
        progress.folder_started(source_folder, destination, len(uids), len(already_done))
    else:
        print(f"\n{source_folder}: {len(uids)} messages; {len(pending)} remaining -> {destination}")
    if not pending:
        if progress is not None:
            progress.folder_finished()
        return False, False
    from .types import IndexContext
    index_context = IndexContext.from_settings(settings, index_store)
    if destination_index_cache is not None:
        was_cached = destination in destination_index_cache
        index = get_or_cache_index(
            destination_index_cache, destination, target, MAX_CACHED_FOLDER_INDICES,
            index_context=index_context,
        )
        if was_cached:
            select_outlook_folder(target, destination)
    else:
        index = ExistingMailboxIndex(
            target, destination,
            index_context=index_context,
        )
    batch_sizer = AdaptiveBatchSizer(min(INITIAL_BATCH_SIZE, settings.batch_size))
    pending_offset = 0
    while pending_offset < len(pending):
        batch_size = batch_sizer.current
        if limit is not None:
            remaining = limit - counters.transferred
            if remaining <= 0:
                if progress is not None:
                    progress.folder_finished(partial=True)
                return True, False
            batch_size = min(batch_size, remaining)
        batch = pending[pending_offset:pending_offset + batch_size]
        pending_offset += len(batch)
        batch_uploaded_before = counters.transferred
        batch_bytes_before = counters.transferred_bytes
        batch_present_before = counters.already_present
        batch_duplicates_before = counters.source_duplicates
        if progress is not None:
            progress.batch_started(len(batch))
        # Header-first fetching saves nothing here: duplicate detection compares
        # the decoded-MIME payload digest, which only exists once the full
        # message is fetched. Every message needs its body either to upload or
        # to prove it is already present; previously journalled UIDs are
        # already excluded from `batch` before this fetch.
        batch_messages = source.fetch(
            batch, [IMAP_FETCH_RFC822, IMAP_FETCH_INTERNALDATE, IMAP_FETCH_FLAGS, *policy.extra_fetch_fields()]
        )
        batch_sizer.observe(
            message_count=len(batch),
            total_bytes=sum(len(data[IMAP_RESPONSE_RFC822]) for data in batch_messages.values()
                            if IMAP_RESPONSE_RFC822 in data),
        )
        precomputed_signatures: dict[bytes, tuple[str, str, str, str]] | None = None
        if index is not None:
            precomputed_signatures = index.prepare_for_batch(
                (data[IMAP_RESPONSE_RFC822] for uid in batch
                 if (data := batch_messages.get(uid)) is not None and IMAP_RESPONSE_RFC822 in data),
            )
        jobs, aliases, identities, gmail_ids = _compute_batch_identities(
            batch, batch_messages,
            source_folder=source_folder,
            uidvalidity=uidvalidity,
            destination=destination,
            policy=policy,
            index=index,
            is_gmail_all=is_gmail_all,
            is_source_trash=is_source_trash,
            known_gmail_ids=known_gmail_ids,
            previously_trashed=previously_trashed,
            ledger=ledger,
            settings=settings,
            counters=counters,
            precomputed_signatures=precomputed_signatures,
        )
        uploading_states: list[tuple[str, int, int, str, TransferState, str | None, int | None, int | None]] = []
        for uid, _message, _flags, _date in jobs:
            digest = identities[uid][1].hex() if identities[uid][1] else None
            uploading_states.append(make_state_record(
                source_folder, uidvalidity, uid, destination,
                TransferState.UPLOADING, digest, None, None))
        if uploading_states:
            ledger.record_upload_state_batch(settings, uploading_states)

        copied_records: list[tuple[str, int, int, str, int | None]] = []
        state_records: list[tuple[str, int, int, str, TransferState, str | None, int | None, int | None]] = []
        gmail_ids_to_record: list[int] = []

        def _on_success(
            uid: int,
            message_size: int,
            receipt: object = None,
            *,
            _gmail_ids: dict[int, int] = gmail_ids,
            _identities: dict[int, tuple[tuple[str, str, str, str] | None, bytes | None]] = identities,
            _aliases: dict[int, list[int]] = aliases,
            _copied_records: list = copied_records,
            _state_records: list = state_records,
            _gmail_ids_to_record: list = gmail_ids_to_record,
        ) -> None:
            _record_success(
                uid, message_size, receipt,
                source_folder=source_folder,
                uidvalidity=uidvalidity,
                destination=destination,
                gmail_ids=_gmail_ids,
                identities=_identities,
                index=index,
                aliases=_aliases,
                counters=counters,
                started_at=started_at,
                progress=progress,
                copied_records=_copied_records,
                state_records=_state_records,
                gmail_ids_to_record=_gmail_ids_to_record,
            )

        _dispatch_uploads(jobs, target, destination, use_multiappend, uploader, _on_success)
        if gmail_ids_to_record:
            known_gmail_ids.batch_add(gmail_ids_to_record)
        if copied_records:
            ledger.record_batch(settings, copied_records)
        if state_records:
            ledger.record_upload_state_batch(settings, state_records)
        _verify_uploads(
            jobs, identities, index,
            settings=settings,
            ledger=ledger,
            source_folder=source_folder,
            uidvalidity=uidvalidity,
            destination=destination,
            aliases=aliases,
        )
        del batch_messages, jobs
        if progress is not None:
            progress.batch_done(
                processed=len(batch),
                uploaded=counters.transferred - batch_uploaded_before,
                already_present=counters.already_present - batch_present_before,
                source_duplicates=counters.source_duplicates - batch_duplicates_before,
                uploaded_bytes=counters.transferred_bytes - batch_bytes_before,
            )
        if limit is not None and counters.transferred >= limit:
            if progress is not None:
                progress.folder_finished(partial=True)
            index.persist()
            return True, True
    if progress is not None:
        progress.folder_finished()
    index.persist()
    return False, False


def migrate(
    settings: Settings,
    ledger: CopyLedger,
    source: IMAPClient,
    target: IMAPClient,
    *,
    limit: int | None = None,
    uploader: ParallelUploader | None = None,
    use_multiappend: bool = False,
    progress: ConsoleProgress | None = None,
    index_store: Any | None = None,
) -> tuple[int, int]:
    """Copy messages from source to destination with verification.

    Orchestrates folder-by-folder migration: computes message identities,
    deduplicates against existing destination content, uploads via the
    selected strategy, and independently verifies each upload against
    destination FETCH content.

    Never modifies the source mailbox. Every successful APPEND is verified
    by fetching the remote message and comparing MIME content before
    claiming verified state.

    Returns:
        Tuple of (newly_transferred, previously_recorded) message counts.
    """
    policy, known_gmail_ids, previously_trashed, target_folders, target_delimiter, known_target_folders = _prepare_migration_context(
        settings, ledger, target,
    )
    counters = _FolderCounters()
    started_at = time.monotonic()
    destination_index_cache: OrderedDict[str, ExistingMailboxIndex] = OrderedDict()

    def report_dedup() -> None:
        if settings.deduplicate_existing:
            print(
                f"  Duplicate protection: {counters.already_present} already in Outlook, "
                f"{counters.source_duplicates} identical source copies not uploaded"
            )

    for source_folder, _target_folder, source_info in iter_migratable_folders(
        source, target_folders, target_delimiter, policy,
        target_provider=settings.destination.provider,
        gmail_all_mail=settings.gmail_all_mail,
    ):
        source_flags, source_delimiter, source_folder = source_info
        folder_info = (source_flags, source_delimiter, source_folder)
        should_stop, print_limit_message = _process_folder(
            settings, ledger, source, target, folder_info,
            policy=policy,
            known_gmail_ids=known_gmail_ids,
            previously_trashed=previously_trashed,
            target_folders=target_folders,
            target_delimiter=target_delimiter,
            known_target_folders=known_target_folders,
            counters=counters,
            started_at=started_at,
            limit=limit,
            progress=progress,
            uploader=uploader,
            use_multiappend=use_multiappend,
            destination_index_cache=destination_index_cache,
            index_store=index_store,
        )
        if should_stop:
            if print_limit_message:
                print("\nTest limit reached; rerun without --limit to finish.")
            report_dedup()
            return counters.transferred, counters.previously_copied
    report_dedup()
    return counters.transferred, counters.previously_copied
