"""Gmail destination adapter: import one physical message, then apply its labels.

The Gmail X-GM-MSGID extension identifies the single physical destination
message. Unlike folders, multiple labels are attached to that same message.
We do not use a user's source Gmail ID as a destination Gmail ID: those
identifiers are mailbox-specific.
"""
from __future__ import annotations

import logging
import re
from hashlib import sha256
from typing import Any

from .config import Settings
from .folders import (
    detect_folder_role, ensure_folder, native_folder_for_source,
    gmail_transferable_flags,
    extract_delimiter, open_source_folder,
    iter_migratable_folders,
)
from .identity import ExistingMailboxIndex, message_fingerprint, message_payload_digest, message_signature, ensure_digest
from .ledger import CopyLedger, make_copy_record, make_state_record
from .providers import source_policy
from .progress import ConsoleProgress
from .execution import AdaptiveBatchSizer
from .constants import (
    GMAIL_VERIFICATION_RETRY_DELAYS, GMAIL_SEARCH_CHUNK_SIZE,
    IMAP_FETCH_RFC822, IMAP_FETCH_FLAGS, IMAP_FETCH_INTERNALDATE,
    IMAP_RESPONSE_RFC822, IMAP_RESPONSE_FLAGS, IMAP_RESPONSE_INTERNALDATE,
    GMAIL_EXT_MSGID, GMAIL_EXT_MSGID_BYTES, GMAIL_SYSTEM_LABEL_PREFIX,
    IMAP_SEARCH_OR, INDEX_REFRESH_MIN_INTERVAL,
)
from .types import Provider, TransferState
from .exceptions import (
    FolderMappingError,
    ProviderError,
    TransferError,
    VerificationError,
)
from .utils import retry_until_clear

logger = logging.getLogger(__name__)


_APPENDUID_RE = re.compile(rb'\[APPENDUID\s+(\d+)\s+(\d+)\]', re.IGNORECASE)


def _log_gmail_dedup_warnings(append_responses: list[tuple[int, Any]]) -> None:
    """Parse APPEND responses and log warnings if Gmail deduplicated messages."""
    for source_uid, response in append_responses:
        if response is None:
            continue
        match = _APPENDUID_RE.search(response if isinstance(response, bytes) else str(response).encode())
        if match:
            appended_uid = int(match.group(2))
            logger.debug("Gmail APPEND returned UID %d for source UID %d", appended_uid, source_uid)


SYSTEM_LABELS = {
    'inbox': r'\Inbox',
    'sent': r'\Sent',
    # Gmail Drafts cannot be reconstructed safely as an ordinary IMAP label.
    # We preserve drafts as archived content under an ordinary user label.
    'drafts': 'Imported Drafts',
    'archive': None,
    'deleted': 'Imported Deleted Items',
    'junk': 'Imported Junk Email',
}


def _all_mail(folders: list[tuple[Any, Any, str]]) -> str:
    from .folders import source_is_gmail_all_mail
    matches = [name for flags, _delimiter, name in folders if source_is_gmail_all_mail(name, flags)]
    if len(matches) != 1:
        raise FolderMappingError('Gmail destination must advertise exactly one selectable All Mail folder')
    return matches[0]


def _destination_label(name: str, flags: Any, delimiter: Any, target_folders: list,
                       separator: str) -> str | None:
    role = detect_folder_role(name, flags)
    if role is not None:
        return SYSTEM_LABELS.get(role)
    folder = native_folder_for_source(name, delimiter, flags, target_folders, separator,
                                      target_provider=Provider.GMAIL)
    return folder


def resolve_gmail_destination_folder(
    source_folder: str,
    source_flags: Any,
    source_delimiter: Any,
    target_folders: list,
    separator: str,
) -> str:
    """Resolve the destination folder for Gmail, handling system labels and All Mail.
    
    Returns the resolved destination folder name (label or All Mail).
    """
    label = _destination_label(source_folder, source_flags, source_delimiter, target_folders, separator)
    if label is None:
        return _all_mail(target_folders)
    if label.startswith(GMAIL_SYSTEM_LABEL_PREFIX):
        return native_folder_for_source(
            source_folder, source_delimiter, source_flags, target_folders, separator,
            target_provider=Provider.GMAIL,
        )
    return label


def _source_identity(settings: Settings, data: dict[bytes, Any], raw: bytes, digest_bytes: bytes | None = None, *, precomputed_signature: tuple[str, str, str, str] | None = None) -> str:
    if settings.source.provider == Provider.GMAIL:
        value = source_policy('gmail').stable_message_id(data)
        return f'gmail:{value}'
    if digest_bytes is None:
        digest_bytes = message_payload_digest(raw)
    fingerprint = message_fingerprint(raw, digest_bytes, precomputed_signature=precomputed_signature)
    if fingerprint is None:
        return f'mime:{sha256(raw).hexdigest()}'
    return f'mime:{fingerprint}'


def _or_chain(pairs: list[list[str]]) -> list[str]:
    if len(pairs) == 1:
        return pairs[0]
    result = pairs[-1]
    for pair in reversed(pairs[:-1]):
        result = [IMAP_SEARCH_OR, *pair, *result]
    return result


def _batch_locate_saved(target: Any, gmail_ids: list[str]) -> dict[str, int]:
    if not gmail_ids:
        return {}
    unique_gmail_ids = list(dict.fromkeys(gmail_ids))
    all_matches: list = []
    for chunk_start in range(0, len(unique_gmail_ids), GMAIL_SEARCH_CHUNK_SIZE):
        chunk = unique_gmail_ids[chunk_start:chunk_start + GMAIL_SEARCH_CHUNK_SIZE]
        if len(chunk) == 1:
            criteria = [GMAIL_EXT_MSGID, chunk[0]]
        else:
            criteria = _or_chain([[GMAIL_EXT_MSGID, gid] for gid in chunk])
        matches = target.search(criteria)
        if matches:
            all_matches.extend(matches)
    if not all_matches:
        return {}
    unique_uids = list(dict.fromkeys(all_matches))
    fetched = target.fetch(unique_uids, [GMAIL_EXT_MSGID])
    result: dict[str, int] = {}
    for uid in unique_uids:
        value = fetched.get(uid, {}).get(GMAIL_EXT_MSGID_BYTES)
        if value is None:
            continue
        gmail_id = str(int(value))
        if gmail_id in result:
            raise ProviderError(f'Gmail returned multiple UIDs {result[gmail_id]} and {uid} for X-GM-MSGID {gmail_id}')
        result[gmail_id] = int(uid)
    return result


def migrate_to_gmail(settings: Settings, ledger: CopyLedger, source: Any,
                     target: Any, *, limit: int | None = None,
                     progress: ConsoleProgress | None = None,
                     index_store: Any | None = None) -> tuple[int, int]:
    """Serialise label operations on a single IMAP session; do not share SELECT state.

    APPEND is never retried blindly: on lost acknowledgement a new run
    searches the destination All Mail by content before attempting it again.
    Uploads stay sequential by design: Gmail does not advertise MULTIAPPEND,
    and pipelining would decouple individual APPEND acknowledgements from
    their per-message outcomes, which the no-blind-retry protocol requires
    us to track.

    Gmail's built-in deduplication prevents actual duplicates: if a message
    is APPENDed again (e.g., after X-GM-MSGID fetch failure), Gmail accepts
    the APPEND but discards the duplicate content, assigning a new UID to
    the existing message. The journal reconciliation on the next run will
    find the message by content digest and mark it verified.
    """
    ledger.bind_scope(settings)
    policy = source_policy(settings.source.provider)
    folders = target.list_folders()
    all_mail = _all_mail(folders)
    separator = extract_delimiter(folders)
    known = {name.casefold() for _, _, name in folders}
    from .types import IndexContext
    index_context = IndexContext.from_settings(settings, index_store)
    index = ExistingMailboxIndex(
        target, all_mail,
        index_context=index_context,
    )
    copied = 0
    previous = 0
    for source_name, destination, source_info in iter_migratable_folders(
        source, folders, separator, policy,
        target_provider=settings.destination.provider,
        gmail_all_mail=settings.gmail_all_mail,
    ):
        flags, source_delimiter, source_name = source_info
        # Gmail requires label names, not folder names. The iterator resolves to folder
        # names (e.g., "[Gmail]/Sent Mail"), but we need label names (e.g., "\\Sent").
        # This intentional re-resolution converts from the generic folder model to
        # Gmail's label-based model. See folders.py:iter_migratable_folders for the
        # generic resolution logic.
        label = _destination_label(source_name, flags, source_delimiter, folders, separator)
        if label and label.startswith(GMAIL_SYSTEM_LABEL_PREFIX):
            destination = resolve_gmail_destination_folder(
                source_name, flags, source_delimiter, folders, separator,
            )
        else:
            destination = all_mail
        if label and not label.startswith(GMAIL_SYSTEM_LABEL_PREFIX):
            ensure_folder(target, label, separator, known)
        validity, uids = open_source_folder(source, source_name)
        recorded = ledger.copied_uids(settings, source_name, validity, destination)
        recorded_count = len(recorded.intersection(uids))
        previous += recorded_count
        if progress is not None:
            progress.folder_started(source_name, destination, len(uids), recorded_count)
        batch_sizer = AdaptiveBatchSizer(settings.batch_size)
        offset = 0
        while offset < len(uids):
            candidates = uids[offset:offset + batch_sizer.current]
            offset += len(candidates)
            batch = [uid for uid in candidates if uid not in recorded]
            if not batch:
                continue
            copied_before = copied
            if progress is not None:
                progress.batch_started(len(batch))
            payloads = source.fetch(batch, [IMAP_FETCH_RFC822, IMAP_FETCH_FLAGS, IMAP_FETCH_INTERNALDATE, *policy.extra_fetch_fields()])
            batch_sizer.observe(
                message_count=len(batch),
                total_bytes=sum(len(data[IMAP_RESPONSE_RFC822]) for data in payloads.values() if IMAP_RESPONSE_RFC822 in data),
            )
            batch_bytes = 0
            gmail_import_records = []
            copied_records = []
            verified_states = []
            remote_uids_for_gmail_id: list[tuple[str, int]] = []
            labels_by_uid: dict[int, str] = {}
            keys_for_batch = []
            for uid in batch:
                record = payloads.get(uid)
                if record is None or IMAP_RESPONSE_RFC822 not in record:
                    raise TransferError(f'Missing source message {source_name!r} UID {uid}')
                raw = record[IMAP_RESPONSE_RFC822]
                signature = message_signature(raw) if settings.source.provider != Provider.GMAIL else None
                digest_bytes = None if settings.source.provider == Provider.GMAIL else message_payload_digest(raw)
                key = _source_identity(settings, record, raw, digest_bytes, precomputed_signature=signature)
                keys_for_batch.append((uid, key, raw, digest_bytes, record, signature))
            gmail_import_map = ledger.gmail_import_batch(settings, [key for _uid, key, _raw, _digest, _rec, _sig in keys_for_batch])
            target_gmail_ids = [gmail_import_map[key] for _uid, key, _raw, _digest, _rec, _sig in keys_for_batch if gmail_import_map.get(key)]
            located_uids = _batch_locate_saved(target, target_gmail_ids) if target_gmail_ids else {}
            
            index.refresh_new_messages(min_interval=INDEX_REFRESH_MIN_INTERVAL)
            remote_uid_by_uid: dict[int, int | None] = {}
            needs_upload: list[tuple[int, str, bytes, bytes, Any, tuple[str, str, str, str] | None]] = []
            
            messages_needing_lookup = []
            for uid, key, raw, digest_bytes, record, signature in keys_for_batch:
                target_gmail_id = gmail_import_map.get(key)
                remote_uid = located_uids.get(target_gmail_id) if target_gmail_id else None
                if remote_uid is None:
                    effective_digest = ensure_digest(raw, digest_bytes)
                    messages_needing_lookup.append((uid, key, raw, effective_digest, record, signature))
                else:
                    remote_uid_by_uid[uid] = remote_uid
            
            if messages_needing_lookup:
                batch_input = [(uid, raw, digest, sig) for uid, key, raw, digest, record, sig in messages_needing_lookup]
                batch_results = index.find_best_matches_batch(batch_input, refresh=False)
                for uid, key, raw, effective_digest, record, signature in messages_needing_lookup:
                    remote_uid = batch_results.get(uid)
                    remote_uid_by_uid[uid] = remote_uid
                    if remote_uid is None:
                        needs_upload.append((uid, key, raw, effective_digest, record, signature))
            
            if needs_upload:
                uploading_states = [
                    make_state_record(source_name, validity, uid, destination,
                                     TransferState.UPLOADING, digest_bytes.hex(), None, None)
                    for uid, _key, _raw, digest_bytes, _rec, _sig in needs_upload
                ]
                ledger.record_upload_state_batch(settings, uploading_states)
            
            batch_processed_local = [0]
            
            def _finalize_batch_records(
                keys_for_batch=keys_for_batch,
                remote_uid_by_uid=remote_uid_by_uid,
                remote_uids_for_gmail_id=remote_uids_for_gmail_id,
                label=label,
                labels_by_uid=labels_by_uid,
                copied_records=copied_records,
                source_name=source_name,
                validity=validity,
                destination=destination,
                verified_states=verified_states,
                gmail_import_records=gmail_import_records,
                _batch_processed_local=batch_processed_local,
            ) -> None:
                for uid, key, raw, digest_bytes, record, _sig in keys_for_batch:
                    effective_digest = ensure_digest(raw, digest_bytes)
                    digest = effective_digest.hex()
                    remote_uid = remote_uid_by_uid.get(uid)
                    if remote_uid is None:
                        continue
                    remote_uids_for_gmail_id.append((key, remote_uid))
                    if label is not None:
                        labels_by_uid[remote_uid] = label
                    copied_records.append(make_copy_record(
                        source_name, validity, uid, destination,
                        policy.stable_message_id(record) if policy.has_stable_cross_folder_id else None))
                    verified_states.append(make_state_record(
                        source_name, validity, uid, destination,
                        TransferState.VERIFIED, digest, None, remote_uid))
                    _batch_processed_local[0] += 1
                if remote_uids_for_gmail_id:
                    all_remote_uids = [remote_uid for _key, remote_uid in remote_uids_for_gmail_id]
                    gmail_ids_batch = target.fetch(all_remote_uids, [GMAIL_EXT_MSGID])
                    for key, remote_uid in remote_uids_for_gmail_id:
                        fetched_data = gmail_ids_batch.get(remote_uid, {})
                        value = fetched_data.get(GMAIL_EXT_MSGID_BYTES)
                        if value is None:
                            raise ProviderError('Gmail destination did not return X-GM-MSGID; cannot safely preserve labels')
                        target_gmail_id = str(int(value))
                        gmail_import_records.append((key, target_gmail_id))
                if labels_by_uid:
                    uids_by_label: dict[str, list[int]] = {}
                    for remote_uid, label_name in labels_by_uid.items():
                        uids_by_label.setdefault(label_name, []).append(remote_uid)
                    for label_name, uids in uids_by_label.items():
                        target.add_gmail_labels(uids, [label_name])
                if gmail_import_records:
                    ledger.record_gmail_import_batch(settings, gmail_import_records)
                if copied_records:
                    ledger.record_batch(settings, copied_records)
                if verified_states:
                    ledger.record_upload_state_batch(settings, verified_states)
            
            appended_uids: list[tuple[int, str, bytes, bytes, Any, tuple[str, str, str, str] | None]] = []
            append_responses: list[tuple[int, Any]] = []
            for uid, _key, raw, _digest_bytes, record, _sig in needs_upload:
                if limit is not None and copied >= limit:
                    break
                append_response = target.append(all_mail, raw,
                              flags=gmail_transferable_flags(record.get(IMAP_RESPONSE_FLAGS, ())),
                              msg_time=record.get(IMAP_RESPONSE_INTERNALDATE))
                appended_uids.append((uid, _key, raw, _digest_bytes, record, _sig))
                append_responses.append((uid, append_response))
                copied += 1
                batch_bytes += len(raw)

            if appended_uids:
                _log_gmail_dedup_warnings(append_responses)
                index.refresh_new_messages(min_interval=INDEX_REFRESH_MIN_INTERVAL)
                precomputed_signatures = {raw: sig for _uid, _key, raw, _digest_bytes, _record, sig in appended_uids if sig is not None}
                index.matching_payloads(
                    [raw for _uid, _key, raw, _digest_bytes, _record, _sig in appended_uids],
                    precomputed_signatures=precomputed_signatures,
                )
                pending_verification = list(appended_uids)

                def _check_verification(
                    remote_uid_by_uid=remote_uid_by_uid,
                    _pending_verification=pending_verification,
                ) -> list:
                    batch_input = [(uid, raw, digest_bytes, sig) for uid, _key, raw, digest_bytes, _record, sig in _pending_verification]
                    batch_results = index.find_best_matches_batch(batch_input, refresh=False)
                    still_pending = []
                    for uid, _key, raw, digest_bytes, _record, sig in _pending_verification:
                        remote_uid = batch_results.get(uid)
                        if remote_uid is not None:
                            remote_uid_by_uid[uid] = remote_uid
                        else:
                            still_pending.append((uid, _key, raw, digest_bytes, _record, sig))
                    return still_pending
                
                def _before_retry() -> None:
                    noop = getattr(target, 'noop', None)
                    if callable(noop):
                        noop()
                    index.refresh_new_messages(min_interval=INDEX_REFRESH_MIN_INTERVAL)
                
                pending_verification = retry_until_clear(
                    _check_verification,
                    GMAIL_VERIFICATION_RETRY_DELAYS,
                    before_retry=_before_retry,
                )
                if pending_verification:
                    _finalize_batch_records()
                    raise VerificationError(f'Gmail accepted APPEND but cannot verify {len(pending_verification)} imported message(s); source unchanged')
            
            if limit is not None and copied >= limit and len(appended_uids) < len(needs_upload):
                _finalize_batch_records()
                if progress is not None:
                    batch_uploaded = copied - copied_before
                    if batch_processed_local[0]:
                        progress.batch_done(processed=batch_processed_local[0], uploaded=batch_uploaded,
                                            already_present=batch_processed_local[0]-batch_uploaded,
                                            source_duplicates=0, uploaded_bytes=batch_bytes)
                    progress.folder_finished(partial=True)
                index.persist()
                return copied, previous
            
            _finalize_batch_records()
            if progress is not None:
                progress.batch_done(
                    processed=batch_processed_local[0], uploaded=copied - copied_before,
                    already_present=batch_processed_local[0] - (copied - copied_before),
                    source_duplicates=0, uploaded_bytes=batch_bytes,
                )
        if progress is not None:
            progress.folder_finished()
    index.persist()
    return copied, previous
