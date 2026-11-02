"""Quarantine duplicate messages to special folders."""
from __future__ import annotations

from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from threading import local
from time import monotonic
from typing import Any
from collections.abc import Callable

from ..adaptive_workers import CompletionCountScaler
from ..constants import MOVE_NOT_SUPPORTED_ERROR, MAX_QUARANTINE_WORKERS, IMAP_FETCH_FLAGS, DIVISION_EPSILON, ADAPTIVE_INITIAL_WORKER_CAP
from ..folders import extract_delimiter, supports_move, verify_uidvalidity
from ..identity import (
    FULL_MESSAGE_PEEK,
    IDENTITY_HEADER_FETCH,
    compute_message_identity,
)
from ..imap import ThreadLocalConnectionPool
from ..constants import PROGRESS_INTERVAL
from ..types import Provider
from ._helpers import ensure_folders_verified_batch, extract_flags
from .report import DuplicateGroup, DuplicateReport, VerificationKey, flat_quarantine_folder
from .verify import verify_move_operations

__all__ = ["quarantine_duplicates"]


def _assert_unchanged_from_response(uid: int, response: dict[int, Any], group: DuplicateGroup) -> None:
    """Verify a UID hasn't changed using pre-fetched response data."""
    data = response.get(uid)
    if data is None:
        raise RuntimeError(f"UID {uid} disappeared from {group.folder!r}; no MOVE performed")
    signature, digest = compute_message_identity(data)
    expected = group.member_signatures.get(uid, (group.message_id, group.sender, group.date, group.subject))
    if signature != expected or digest.hex() != group.mime_digest:
        raise RuntimeError(f"UID {uid} changed in {group.folder!r}; no MOVE performed")
    flags = sorted(flag.decode("ascii", "replace") for flag in extract_flags(data))
    if flags != group.flags:
        raise RuntimeError(f"UID {uid} flags changed in {group.folder!r}; no MOVE performed")


def _quarantine_targets(client: Any, groups: list[DuplicateGroup]) -> dict[str, str]:
    advertised = client.list_folders()
    delimiter = extract_delimiter(advertised)
    known = {name.casefold() for _flags, _sep, name in advertised}
    targets: dict[str, str] = {}
    target_names: list[str] = []
    for group in groups:
        target = flat_quarantine_folder(group.folder, delimiter)
        targets[group.folder] = target
        target_names.append(target)
    ensure_folders_verified_batch(client, target_names, delimiter, known, context="Quarantine folder")
    return targets


def _verify_new_quarantine_messages(
    client: Any,
    groups: list[DuplicateGroup],
    targets: dict[str, str],
) -> int:
    confirmed = 0
    by_target: dict[str, list[DuplicateGroup]] = {}
    for group in groups:
        by_target.setdefault(targets[group.folder], []).append(group)
    for target, target_groups in by_target.items():
        expected: set[VerificationKey] = set()
        for group in target_groups:
            for uid in group.duplicate_uids:
                if uid in group.quarantined_uids:
                    signature = group.member_signatures.get(uid, (group.message_id, group.sender, group.date, group.subject))
                    expected.add(VerificationKey.from_identity(target, signature, group.mime_digest))
        if not expected:
            continue
        verify_move_operations(client, target, expected)
        for group in target_groups:
            for uid in group.duplicate_uids:
                if uid in group.quarantined_uids:
                    group.verified_uids.append(uid)
                    confirmed += 1
    return confirmed


class _QuarantineWorker:
    """Keep the authenticated connection thread-local."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._pool = ThreadLocalConnectionPool(connection_factory)
        self._thread_local = local()

    def _get_selected_folder(self) -> str | None:
        return getattr(self._thread_local, 'selected_folder', None)

    def _set_selected_folder(self, folder: str) -> None:
        self._thread_local.selected_folder = folder

    def process(self, group: DuplicateGroup, uid: int, target: str) -> int:
        client = self._pool.get()
        current_folder = self._get_selected_folder()
        if current_folder != group.folder:
            selected = client.select_folder(group.folder, readonly=False)
            verify_uidvalidity(selected, group.folder, group.uidvalidity)
            self._set_selected_folder(group.folder)
        candidate_response = client.fetch(
            [uid],
            [IDENTITY_HEADER_FETCH, FULL_MESSAGE_PEEK, IMAP_FETCH_FLAGS]
        )
        _assert_unchanged_from_response(uid, candidate_response, group)
        client.move([uid], target)
        return uid

    def close(self) -> None:
        self._pool.close()


def quarantine_duplicates(
    client: Any,
    report: DuplicateReport,
    *,
    provider: str,
    workers: int = 1,
    adaptive: bool = False,
    connection_factory: Callable[[], Any] | None = None,
    progress_interval: int = PROGRESS_INTERVAL,
) -> None:
    """Quarantine duplicate copies using bounded independent IMAP sessions.

    The scan is read-only and performed before cleanup. Each worker establishes
    its own authenticated connection, revalidates the keeper and candidate, and
    issues exactly one MOVE. A failed or uncertain MOVE is *not* retried. We stop
    scheduling further jobs, drain already-running jobs, and persist acknowledged
    successes through the caller's finally block.

    Without a connection factory, the original serial operation is retained for
    existing integrations and tests. Caller must supply the factory for >1 workers.
    """
    if provider == Provider.GMAIL:
        raise ValueError("Gmail quarantine is disabled; read-only duplicate reports are supported")
    if not 1 <= workers <= MAX_QUARANTINE_WORKERS:
        raise ValueError(f"Quarantine workers must be between 1 and {MAX_QUARANTINE_WORKERS}")
    if progress_interval < 1:
        raise ValueError("Progress interval must be positive")
    if workers > 1 and connection_factory is None:
        raise ValueError("Parallel quarantine requires independent IMAP connection factory")
    if not supports_move(client):
        raise RuntimeError(f"{MOVE_NOT_SUPPORTED_ERROR}; no messages were changed")
    eligible = [group for group in report.groups if group.eligible]
    if not eligible:
        return

    targets = _quarantine_targets(client, eligible)
    if workers == 1 and connection_factory is None:
        completed = 0
        current_folder: str | None = None
        for group in eligible:
            if current_folder != group.folder:
                selected = client.select_folder(group.folder, readonly=False)
                verify_uidvalidity(selected, group.folder, group.uidvalidity)
                current_folder = group.folder
            all_uids = [group.keeper_uid] + group.duplicate_uids
            batch_response = client.fetch(all_uids, [IDENTITY_HEADER_FETCH, FULL_MESSAGE_PEEK, IMAP_FETCH_FLAGS])
            for uid in all_uids:
                _assert_unchanged_from_response(uid, batch_response, group)
            if group.duplicate_uids:
                client.move(group.duplicate_uids, targets[group.folder])
                group.quarantined_uids.extend(group.duplicate_uids)
                completed += len(group.duplicate_uids)
                if completed % progress_interval == 0:
                    print(f"[Dedupe] Quarantined {completed:,}/{report.eligible_candidates:,}", flush=True)
        print(f"[Dedupe] MOVE acknowledged for {completed:,}/{report.eligible_candidates:,}; "
              "verifying destination content...", flush=True)
        confirmed = _verify_new_quarantine_messages(client, eligible, targets)
        print(f"[Dedupe] Independently verified {confirmed:,} destination messages", flush=True)
        return

    session_factory = connection_factory
    worker = _QuarantineWorker(session_factory)
    pending_jobs = deque()
    for group in eligible:
        selected = client.select_folder(group.folder, readonly=True)
        verify_uidvalidity(selected, group.folder, group.uidvalidity)
        keeper_response = client.fetch([group.keeper_uid], [IDENTITY_HEADER_FETCH, FULL_MESSAGE_PEEK, IMAP_FETCH_FLAGS])
        _assert_unchanged_from_response(group.keeper_uid, keeper_response, group)
        for uid in group.duplicate_uids:
            pending_jobs.append((group, uid, targets[group.folder]))
    in_flight: dict[Future[int], tuple[DuplicateGroup, int]] = {}
    completed = 0
    first_error: Exception | None = None
    initial_workers = min(ADAPTIVE_INITIAL_WORKER_CAP, workers) if adaptive else workers
    scaler = CompletionCountScaler(workers, initial_workers) if adaptive else None
    active_workers = scaler.active_workers if scaler else workers
    start = monotonic()
    print(f"[Dedupe] Parallel quarantine: {active_workers} initial worker(s), "
          f"{workers} maximum; {report.eligible_candidates:,} candidate(s)", flush=True)
    try:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="imap-quarantine") as pool:
            while pending_jobs or in_flight:
                while first_error is None and pending_jobs and len(in_flight) < active_workers:
                    group, uid, target = pending_jobs.popleft()
                    future = pool.submit(worker.process, group, uid, target)
                    in_flight[future] = (group, uid)
                if not in_flight:
                    break
                done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                for future in done:
                    group, uid = in_flight.pop(future)
                    try:
                        acknowledged_uid = future.result()
                    except Exception as error:
                        if first_error is None:
                            first_error = error
                            print(f"[Dedupe] Quarantine failed for {group.folder!r} UID {uid}; "
                                  "stopping new work and waiting for active workers.", flush=True)
                    else:
                        group.quarantined_uids.append(acknowledged_uid)
                        completed += 1
                if completed and (completed % progress_interval == 0 or not pending_jobs and not in_flight):
                    duration = max(monotonic() - start, DIVISION_EPSILON)
                    print(f"[Dedupe] Quarantined {completed:,}/{report.eligible_candidates:,} "
                          f"({completed / report.eligible_candidates:.0%}), "
                          f"{completed / duration:.2f} messages/s, {active_workers} worker(s)", flush=True)
                if scaler and first_error is None:
                    scaler.adjust_if_needed(completed)
                    active_workers = scaler.active_workers
    finally:
        worker.close()
    if first_error is None:
        print("[Dedupe] All MOVE responses acknowledged; verifying quarantine content...", flush=True)
        confirmed = _verify_new_quarantine_messages(client, eligible, targets)
        print(f"[Dedupe] Independently verified {confirmed:,} destination messages", flush=True)
    if first_error is not None:
        raise RuntimeError(
            f"Quarantine stopped after {completed:,} acknowledged MOVE(s); "
            f"{report.eligible_candidates - completed:,} remain or require re-scan. "
            "Some in-flight MOVEs may have succeeded without acknowledgement. "
            "Re-run the scan before another cleanup."
        ) from first_error
