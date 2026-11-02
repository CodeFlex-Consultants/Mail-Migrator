"""Read-only remote audit and explicit, verified repair planning.

A completed SQLite record is never proof that the destination still contains
that message. Verification fetches the remote message and compares MIME content.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from .config import Settings
from .folders import (
    is_noselect_folder, extract_delimiter, read_uidvalidity,
    iter_migratable_folders, open_source_folder,
)
from .identity import ExistingMailboxIndex, fetch_raw_messages_lenient, message_payload_digest, FULL_MESSAGE_PEEK, get_or_cache_index
from .folders import select_outlook_folder
from .ledger import CopyLedger
from .providers import source_policy
from .progress import ConsoleProgress
from .constants import UPLOAD_VERIFY_BATCH, MAX_CACHED_FOLDER_INDICES, AUDIT_FETCH_BATCH
from .utils import chunks
from .exceptions import UidValidityError
from .batch_helpers import BatchStateRecorder, VerifiedMessageBatch


@dataclass(slots=True)
class AuditResult:
    scanned: int = 0
    verified: int = 0
    missing: int = 0
    unverifiable: int = 0
    per_folder: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.missing == self.unverifiable == 0


def audit_mailboxes(
    settings: Settings, ledger: CopyLedger, source: Any, target: Any,
    *, repair: bool = False, progress: ConsoleProgress | None = None,
    index_store: Any | None = None,
) -> AuditResult:
    """Compare *every* source message with remote destination, not just the journal.

    --repair removes a journal entry only when the destination is proven absent.
    The ordinary migration pass can then re-upload those messages. Missing or
    unidentifiable emails never authorise deletion from the source.
    """
    from .types import IndexContext
    result = AuditResult()
    policy = source_policy(settings.source.provider)
    target_folders = target.list_folders()
    separator = extract_delimiter(target_folders)
    available = {name.casefold() for _, _, name in target_folders}
    cached_indices: OrderedDict[str, ExistingMailboxIndex] = OrderedDict()
    gmail_aggregate = policy.has_stable_cross_folder_id
    index_context = IndexContext.from_settings(settings, index_store)
    for folder, target_folder, source_info in iter_migratable_folders(
        source, target_folders, separator, policy,
        target_provider=settings.destination.provider,
        gmail_all_mail=settings.gmail_all_mail,
    ):
        _flags, _source_separator, folder = source_info
        validity, uids = open_source_folder(source, folder)
        present = set(ledger.copied_uids(settings, folder, validity, target_folder))
        counts = {'scanned': 0, 'verified': 0, 'missing': 0, 'unverifiable': 0}
        result.per_folder[folder] = counts
        if not uids:
            if progress is not None:
                progress.audit_batch(folder, scanned=0, total=0, verified=0, missing=0, unverifiable=0)
            continue
        if target_folder.casefold() not in available:
            counts['missing'] += len(uids)
            result.missing += len(uids)
            result.scanned += len(uids)
            if progress is not None:
                progress.audit_batch(folder, scanned=len(uids), total=len(uids),
                                     verified=0, missing=len(uids), unverifiable=0)
            if repair:
                batch_invalidations = [(folder, validity, uid, target_folder) for uid in uids if uid in present]
                for chunk in chunks(batch_invalidations, UPLOAD_VERIFY_BATCH):
                    ledger.invalidate_copy_batch(settings, list(chunk))
            continue
        index = get_or_cache_index(
            cached_indices, target_folder, target, MAX_CACHED_FOLDER_INDICES,
            index_context=index_context,
        )
        extra_indices: dict[str, ExistingMailboxIndex] = {}
        if gmail_aggregate and policy.is_aggregate_folder(source_info):
            for candidate_flags, _d, candidate in target_folders:
                if candidate.casefold() == target_folder.casefold() or is_noselect_folder(candidate_flags):
                    continue
                extra_indices[candidate] = get_or_cache_index(
                    cached_indices, candidate, target, MAX_CACHED_FOLDER_INDICES,
                    index_context=index_context,
                )
        select_outlook_folder(target, target_folder)
        for offset in range(0, len(uids), UPLOAD_VERIFY_BATCH):
            batch = uids[offset:offset + UPLOAD_VERIFY_BATCH]
            with BatchStateRecorder(settings, ledger) as state_recorder:
                batch_invalidations = []
                unfound: list[tuple[int, bytes, tuple[str, str, str, str], bytes]] = []
                for uid, raw, (signature, digest) in VerifiedMessageBatch(source, folder, batch, index, refresh_index=(offset == 0)):
                    result.scanned += 1
                    counts['scanned'] += 1
                    if signature is None:
                        if index.find_exact_raw(raw) is not None:
                            result.verified += 1
                            counts['verified'] += 1
                        else:
                            result.unverifiable += 1
                            counts['unverifiable'] += 1
                        continue
                    found = index.contains_remote_with_refetch(signature, digest)
                    if not found and gmail_aggregate and policy.is_aggregate_folder(source_info):
                        unfound.append((uid, raw, signature, digest))
                    else:
                        if found:
                            result.verified += 1
                            counts['verified'] += 1
                            if uid in present:
                                state_recorder.add(folder, validity, uid, target_folder, digest)
                        else:
                            result.missing += 1
                            counts['missing'] += 1
                            if repair and uid in present:
                                batch_invalidations.append((folder, validity, uid, target_folder))
                if unfound:
                    raws = [raw for _, raw, _, _ in unfound]
                    unfound_signatures = {signature for _, _, signature, _ in unfound}
                    found_uids: set[int] = set()
                    for candidate_flags, _d, candidate in target_folders:
                        if candidate.casefold() == target_folder.casefold() or is_noselect_folder(candidate_flags):
                            continue
                        other = extra_indices[candidate]
                        has_matching_signature = any(
                            sig in other.by_signature for sig in unfound_signatures
                        )
                        if not has_matching_signature:
                            continue
                        select_outlook_folder(target, candidate)
                        other.matching_payloads(raws)
                        for uid, _raw, signature, digest in unfound:
                            if uid not in found_uids and other.contains_remote(signature, digest):
                                found_uids.add(uid)
                    select_outlook_folder(target, target_folder)
                    for uid, _raw, _signature, digest in unfound:
                        if uid in found_uids:
                            result.verified += 1
                            counts['verified'] += 1
                            if uid in present:
                                state_recorder.add(folder, validity, uid, target_folder, digest)
                        else:
                            result.missing += 1
                            counts['missing'] += 1
                            if repair and uid in present:
                                batch_invalidations.append((folder, validity, uid, target_folder))
            if batch_invalidations:
                ledger.invalidate_copy_batch(settings, batch_invalidations)
            if progress is not None:
                progress.audit_batch(folder, scanned=counts["scanned"], total=len(uids),
                                     verified=counts["verified"], missing=counts["missing"],
                                     unverifiable=counts["unverifiable"])
    return result


@dataclass(slots=True)
class ReconciliationResult:
    verified: int = 0
    released_for_retry: int = 0
    unresolved: int = 0


def reconcile_uncertain_uploads(
    settings: Settings, ledger: CopyLedger, source: Any, target: Any,
    *, progress: ConsoleProgress | None = None,
    index_store: Any | None = None,
) -> ReconciliationResult:
    """Repair *uncertain* journal states without auditing all historical mail.

    A lost APPEND acknowledgement cannot be retried immediately. Inspect the
    actual destination bytes first; only clear an acknowledged journal entry
    after the candidate is independently proven absent from its folder.
    Verified historical copies are intentionally never revisited here.
    """
    from .types import IndexContext
    result = ReconciliationResult()
    records = ledger.uncertain_transfers(settings)
    if not records:
        return result
    if progress is not None:
        progress.stage(f"Reconciling {len(records)} interrupted/unverified upload states")
    by_folder: dict[tuple[str, str, int], list[int]] = {}
    for folder, validity, uid, destination, _status in records:
        by_folder.setdefault((folder, destination, validity), []).append(uid)
    available = {name.casefold() for _, _, name in target.list_folders()}
    cached_indices: OrderedDict[str, ExistingMailboxIndex] = OrderedDict()
    index_context = IndexContext.from_settings(settings, index_store)
    for (folder, destination, validity), uids in by_folder.items():
        metadata = source.select_folder(folder, readonly=True)
        try:
            folder_validity = read_uidvalidity(metadata, folder)
        except UidValidityError:
            result.unresolved += len(uids)
            continue
        if folder_validity != validity:
            result.unresolved += len(uids)
            continue
        if destination.casefold() not in available:
            batch_invalidations = [(folder, validity, uid, destination) for uid in uids]
            for chunk in chunks(batch_invalidations, UPLOAD_VERIFY_BATCH):
                ledger.invalidate_copy_batch(settings, list(chunk))
            result.released_for_retry += len(uids)
            continue
        index = get_or_cache_index(
            cached_indices, destination, target, MAX_CACHED_FOLDER_INDICES,
            index_context=index_context,
        )
        for start in range(0, len(uids), AUDIT_FETCH_BATCH):
            batch = uids[start:start + AUDIT_FETCH_BATCH]
            fetched = source.fetch(batch, [FULL_MESSAGE_PEEK])
            raw_by_uid, batch_unresolved = fetch_raw_messages_lenient(fetched, batch, folder)
            if batch_unresolved:
                result.unresolved += batch_unresolved
            select_outlook_folder(target, destination)
            index.prepare_for_batch(raw_by_uid.values())
            with BatchStateRecorder(settings, ledger) as state_recorder:
                batch_invalidations = []
                for uid, raw in raw_by_uid.items():
                    digest = message_payload_digest(raw)
                    remote_uid = index.find_best_match(raw, precomputed_digest=digest, max_raw_scan=10_000)
                    if remote_uid is not None:
                        state_recorder.add(folder, validity, uid, destination, digest, target_uid=remote_uid)
                        result.verified += 1
                    else:
                        batch_invalidations.append((folder, validity, uid, destination))
                        result.released_for_retry += 1
            if batch_invalidations:
                ledger.invalidate_copy_batch(settings, batch_invalidations)
    if progress is not None:
        progress.stage(f"Reconciled uploads: verified={result.verified}, "
                       f"retry eligible={result.released_for_retry}, unresolved={result.unresolved}")
    return result
