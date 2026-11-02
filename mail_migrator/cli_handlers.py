"""CLI mode handlers for Mail Migrator."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from collections.abc import Iterator

from .audit import audit_mailboxes, reconcile_uncertain_uploads
from .auth import build_authenticator
from .backup import backup_source
from .config import Settings
from .constants import EXIT_SUCCESS, EXIT_INCOMPLETE
from .dedupe import quarantine_duplicates, save_duplicate_report, scan_destination
from .engine import migrate, supports_multiappend
from .execution import AutomaticSync, choose_transfer_strategy
from .gmail_destination import migrate_to_gmail
from .imap import connect, ParallelUploader
from .ledger import CopyLedger
from .index_store import IndexStore
from .locking import migration_lock
from .progress import ConsoleProgress
from .reporting import MigrationReport
from .source_cleanup import cleanup_verified_source
from .types import Provider
from .exceptions import ConfigurationError


__all__ = [
    "run_backup",
    "run_audit",
    "run_repair",
    "run_migration",
    "run_destination_deduplication",
]


def run_backup(
    settings: Settings,
    source,
    backup_path: Path,
    progress: ConsoleProgress,
) -> tuple[MigrationReport, int]:
    """Export source EML backup and return (report, exit_code)."""
    progress.stage("Exporting source EML backup")
    backup = backup_source(settings, source, backup_path, progress=progress)
    print(f'EML backup: {backup.files_written} created, '
          f'{backup.already_present} already present, {backup.total_bytes} source bytes')
    report = MigrationReport(source=settings.source.email, destination=settings.destination.email)
    report.finish('completed')
    return report, EXIT_SUCCESS


def run_audit(
    settings: Settings,
    ledger: CopyLedger,
    source,
    target,
    progress: ConsoleProgress,
    *,
    index_store: IndexStore | None = None,
) -> tuple[MigrationReport, int]:
    """Run independent audit and return (report, exit_code)."""
    progress.stage("Independently auditing destination messages")
    audit = audit_mailboxes(settings, ledger, source, target, progress=progress, index_store=index_store)
    status = 'completed' if audit.complete else 'incomplete'
    report = MigrationReport.from_audit(audit, source=settings.source.email, destination=settings.destination.email, status=status)
    print(f"Audit: {audit.verified}/{audit.scanned} verified; "
          f"{audit.missing} missing; {audit.unverifiable} unverifiable")
    if not audit.complete:
        return report, EXIT_INCOMPLETE
    return report, EXIT_SUCCESS


def run_repair(
    settings: Settings,
    ledger: CopyLedger,
    source,
    target,
    progress: ConsoleProgress,
    limit: int | None = None,
    *,
    index_store: IndexStore | None = None,
) -> tuple[MigrationReport, int]:
    """Run repair mode and return (report, exit_code)."""
    progress.stage("Auditing recorded copies and planning repairs")
    audit = audit_mailboxes(settings, ledger, source, target, repair=True, progress=progress, index_store=index_store)
    print(f"Repair plan: {audit.missing} missing, {audit.unverifiable} unverifiable; "
          "previously recorded missing copies are now eligible for reimport.")
    
    if audit.missing == 0:
        print("No missing messages to repair.")
        report = MigrationReport.from_audit(audit, source=settings.source.email, destination=settings.destination.email, status='completed')
        return report, EXIT_SUCCESS
    
    progress.stage("Reimporting missing messages")
    if settings.destination.provider == Provider.GMAIL:
        new_count, prior_count = migrate_to_gmail(settings, ledger, source, target, limit=limit, progress=progress, index_store=index_store)
    else:
        new_count, prior_count = migrate(settings, ledger, source, target, limit=limit, progress=progress, index_store=index_store)
    print(f"Repair: {new_count} reimported, {prior_count} already present")
    
    progress.stage("Final destination audit after repair")
    final = audit_mailboxes(settings, ledger, source, target, progress=progress, index_store=index_store)
    status = 'incomplete' if not final.complete else 'completed'
    report = MigrationReport.from_audit(final, source=settings.source.email, destination=settings.destination.email, status=status)
    report.uploaded = new_count
    if not final.complete:
        print(f"Repair incomplete: {final.missing} absent, {final.unverifiable} unverifiable")
        return report, EXIT_INCOMPLETE
    return report, EXIT_SUCCESS


def run_migration(
    settings: Settings,
    args: argparse.Namespace,
    ledger: CopyLedger,
    source,
    target,
    source_trash,
    delete_mode: bool,
    progress: ConsoleProgress,
    dest_auth=None,
    *,
    index_store: IndexStore | None = None,
) -> tuple[MigrationReport, int]:
    """Run full migration and return (report, exit_code)."""
    reconciliation = reconcile_uncertain_uploads(
        settings, ledger, source, target, progress=progress, index_store=index_store,
    )
    report = MigrationReport(source=settings.source.email, destination=settings.destination.email)
    if reconciliation.unresolved:
        report.warnings.append(
            f"{reconciliation.unresolved} previous transfers could not be reconciled"
        )
    
    strategy = choose_transfer_strategy(
        settings, parallel=args.parallel,
        multiappend_available=supports_multiappend(target),
        disable_multiappend=args.no_multiappend,
    )
    multiappend = strategy.kind == 'multiappend'
    uploader = None
    if multiappend:
        print("Upload: automatically selected server-advertised MULTIAPPEND")
    elif strategy.kind == 'gmail':
        print('Upload: Gmail label-aware importer (serialised IMAP commands)')
    elif strategy.kind == 'parallel':
        uploader = ParallelUploader(settings.destination, dest_auth,
                                    strategy.workers, adaptive=strategy.adaptive)
        print(f"Upload: {strategy.workers} maximum concurrent connections" +
              (' (adaptive)' if strategy.adaptive else ' (fixed)'))
    else:
        print("Upload: sequential APPEND")
    print("Verification: ON (independent destination content check per upload batch)")
    print(f"Destination deduplication: {'ON' if settings.deduplicate_existing else 'OFF'}")
    
    transferred = already_recorded = 0
    maximum_passes = 1 if args.limit is not None else (args.sync_passes or 5)
    synchronizer = AutomaticSync(
        max_passes=maximum_passes,
        minimum_passes=min(maximum_passes, 2),
    )
    try:
        while True:
            progress.pass_started(synchronizer.completed + 1, maximum_passes)
            if settings.destination.provider == Provider.GMAIL:
                new_count, prior_count = migrate_to_gmail(
                    settings, ledger, source, target, limit=args.limit, progress=progress,
                    index_store=index_store,
                )
            else:
                new_count, prior_count = migrate(
                    settings, ledger, source, target,
                    limit=args.limit, uploader=uploader, use_multiappend=multiappend,
                    progress=progress, index_store=index_store,
                )
            transferred += new_count
            already_recorded = prior_count
            if args.limit is not None:
                break
            if not synchronizer.record_pass(new_count):
                break
    finally:
        if uploader is not None:
            uploader.close()
    
    sync_unsettled = (args.limit is None and synchronizer.exhausted)
    if sync_unsettled and args.sync_passes is None:
        print("[Sync warning] New mail was still appearing at the 5-pass ceiling. "
              "Rerun to catch later arrivals.")
        report.warnings.append('Incremental synchronisation did not reach a quiet pass')
    if delete_mode and sync_unsettled:
        print("[Cleanup blocked] Synchronisation did not settle; source mail untouched.")
        report.finish('incomplete')
        return report, EXIT_INCOMPLETE
    
    report.uploaded = transferred
    report.previously_recorded = already_recorded
    print(f"[Sync summary] {transferred:,} new uploads, {already_recorded:,} previously recorded "
          "in the last pass.")
    
    if delete_mode:
        assert source_trash is not None
        print("Copy stage succeeded. Independently verifying remote destination before source cleanup...")
        progress.stage("Moving independently verified originals to source Trash")
        result = cleanup_verified_source(
            settings, ledger, source, target, trash_folder=source_trash,
            progress=progress, index_store=index_store,
        )
        print(f"Source cleanup: {result.moved_to_trash} moved to Trash; "
              f"{result.unverified} not verified; {result.not_recorded} not recorded as copied.")
        report.source_moved_to_trash = result.moved_to_trash
        if result.unverified or result.not_recorded:
            report.finish('incomplete')
            report.warnings.append('Some source messages were not verified and were left in place')
            print("Unverified or unmatched source messages were LEFT IN PLACE. "
                  "Review them before considering migration complete.")
            return report, 3
        print("Source Trash was NOT emptied; its provider retention rules still apply.")
    else:
        print("Verify message counts and attachments in the destination webmail before closing the source account.")
    
    states = ledger.transfer_states(settings)
    if sync_unsettled and args.sync_passes is None:
        report.finish('completed_with_warnings')
        return report, 2
    if states.get('acknowledged', 0) or states.get('uploading', 0):
        report.warnings.append('Some uploads lack independent destination verification')
        report.finish('completed_with_warnings')
        return report, 2
    report.finish('completed')
    return report, 0


def _destination_auth_kwargs(settings: Settings) -> dict[str, bool]:
    """Return authenticator kwargs for password-based destination auth."""
    if settings.destination.auth == 'password':
        return {'use_saved_password': True, 'save_password': True}
    return {}


@contextmanager
def _destination_session(settings: Settings, purpose: str) -> Iterator[Any]:
    """Context manager for destination-only sessions with auth, lock, and cleanup."""
    authentication = build_authenticator(settings.destination, **_destination_auth_kwargs(settings))
    with migration_lock(settings):
        target = connect(settings.destination, authentication, purpose=f"DESTINATION {purpose}")
        try:
            yield target
        finally:
            target.logout()


def run_destination_deduplication(
    settings: Settings,
    args: argparse.Namespace,
    report_directory: Path,
) -> int:
    """Read and optionally quarantine destination duplicates; never connect to source."""
    if args.quarantine_duplicates and settings.destination.provider == Provider.GMAIL:
        raise ConfigurationError("Gmail duplicate cleanup is report-only because IMAP labels overlap")
    with _destination_session(settings, "deduplication") as target:
        print("[Dedupe] Destination scan is read-only; source mailbox is not accessed.", flush=True)
        report = scan_destination(
            target, email=settings.destination.email, host=settings.destination.host,
            provider=settings.destination.provider,
        )
        json_path, csv_path = save_duplicate_report(report, report_directory)
        print(f"[Dedupe] Found {report.candidates:,} confirmed extra copies across {len(report.groups):,} "
              "groups ({report.eligible_candidates:,} eligible for quarantine); "
              f"{report.review_candidates:,} lookalike(s) for manual review; "
              f"{report.unindexable_messages:,} message(s) lacked sufficient reliable headers.", flush=True)
        print(f"[Dedupe] Reports: {json_path} and {csv_path}", flush=True)
        if args.quarantine_duplicates:
            strategy = choose_transfer_strategy(
                settings, parallel=args.parallel, multiappend_available=False,
            )
            print("[Dedupe] Quarantining verified, same-folder matches only. No EXPUNGE.", flush=True)
            try:
                quarantine_duplicates(
                    target, report, provider=settings.destination.provider,
                    workers=strategy.workers,
                    adaptive=strategy.adaptive,
                    connection_factory=lambda: connect(
                        settings.destination, build_authenticator(settings.destination, **_destination_auth_kwargs(settings)),
                        purpose="DEDUPLICATION worker"
                    ),
                )
            finally:
                save_duplicate_report(report, report_directory, stem=json_path.stem)
            print(f"[Dedupe] {report.verified_quarantined:,}/{report.quarantined:,} acknowledged "
                  "MOVEs independently verified in destination recovery folders.", flush=True)
        return 0


def run_quarantine_inspection(settings: Settings) -> int:
    """Inspect only the destination mailbox; never connect to or modify source."""
    from .dedupe import inspect_quarantine
    
    with _destination_session(settings, "quarantine inspection") as target:
        print("[Dedupe inspect] Read-only: inspecting server folders and previous reports.", flush=True)
        found_quarantine = inspect_quarantine(target)
        return 0 if found_quarantine else 3
