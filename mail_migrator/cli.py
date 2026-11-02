"""Command-line interface; transport and migration policy are injectable modules."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import sys
from .cli_handlers import (
    _destination_auth_kwargs, run_audit, run_backup, run_destination_deduplication,
    run_migration, run_quarantine_inspection,
    run_repair,
)
from .locking import migration_lock
from .preflight import run_preflight
from .reporting import MigrationReport, configure_file_logging
from .progress import ConsoleProgress
from .execution import ExecutionMode, choose_transfer_strategy, resolve_mode
from .constants import BYTES_PER_GIB, EXIT_INTERRUPT, IMAP_SEARCH_ALL

from .auth import build_authenticator
from .credentials import system_password_store
from .config import Settings
from .constants import MAX_PARALLEL_UPLOADS
from .exceptions import ConfigurationError, DestinationBindingError
from .folders import (
    extract_delimiter,
    iter_migratable_folders,
)
from .imap import connect, ReconnectingSession
from .ledger import CopyLedger, default_ledger_path
from .index_store import IndexStore
from .utils import mkdir_private
from .source_cleanup import preflight_source_cleanup
from .types import Provider
from .providers import source_policy


def _find_install_dir() -> Path:
    candidate = Path(__file__).resolve().parent.parent
    if (candidate / "config.json").exists() or (candidate / "config.example.json").exists():
        return candidate
    cwd = Path.cwd()
    if (cwd / "config.json").exists() or (cwd / "config.example.json").exists():
        return cwd
    return candidate


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Migrate IMAP mail; optionally move verified source copies to Trash")
    install_dir = _find_install_dir()
    parser.add_argument("--config", type=Path, default=install_dir / "config.json")
    parser.add_argument("--shared-app", type=Path, default=install_dir / "microsoft_app.json")
    parser.add_argument("--ledger", type=Path, help="Explicit SQLite migration history path")
    parser.add_argument("--limit", type=int, help="Copy at most N new messages")
    parser.add_argument("--parallel", help=f"Optional fixed IMAP workers (1-{MAX_PARALLEL_UPLOADS}) for uploads or duplicate cleanup; automatic by default")
    parser.add_argument("--sync-passes", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--dedupe-destination", action="store_true",
                        help="Read-only duplicate inventory of destination mailbox; produces JSON/CSV report")
    parser.add_argument("--inspect-quarantine", action="store_true",
                        help="Read-only IMAP inventory of quarantine folders and comparison with prior cleanup report")
    parser.add_argument("--quarantine-duplicates", action="store_true",
                        help="With --dedupe-destination, MOVE verified same-folder duplicates to a recovery folder")
    parser.add_argument("--confirm-destination-email", metavar="EMAIL",
                        help="Required for duplicate quarantine; must exactly match destination email")
    parser.add_argument("--verify", action="store_true", help="Read-only remote audit of all source mail")
    parser.add_argument("--repair-missing", action="store_true",
                        help="Audit and explicitly reimport journalled messages absent from destination")
    parser.add_argument("--preflight", action="store_true",
                        help="Check credentials and discover folders, without uploading")
    parser.add_argument("--report-dir", type=Path, help="Write JSON/CSV reports and rotating logs here")
    parser.add_argument("--backup-eml", type=Path,
                        help="Export original messages to a resumable local EML archive")
    parser.add_argument("--backup-only", action="store_true", help="Only export source EML messages")
    parser.add_argument("--version", action="version", version="Mail Migrator 1.0.0")
    parser.add_argument("--init-config", type=Path, metavar="PATH",
                        help="Write a new example profile and exit")
    parser.add_argument("--no-multiappend", action="store_true", help="Use parallel APPEND even if MULTIAPPEND is supported")
    parser.add_argument("--check-connections", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true", help="List folder mappings and message counts, without any changes")
    parser.add_argument("--delete-after-copy", action="store_true",
                        help="After a FULL successful copy, verify remote messages and MOVE source copies to Trash (no EXPUNGE)")
    parser.add_argument("--confirm-source-email", metavar="EMAIL",
                        help="Required with delete mode; must exactly match the source email address")
    source_password = parser.add_mutually_exclusive_group()
    source_password.add_argument("--update-source-password", action="store_true",
                                 help="Force a source password prompt even if a saved password still works")
    source_password.add_argument("--forget-source-password", action="store_true",
                                 help="Erase the saved source password and exit without connecting")
    return parser


def _run_deduplication(settings: Settings, args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Validate and run destination deduplication."""
    if any((args.limit is not None, args.backup_eml is not None, args.delete_after_copy,
            args.confirm_source_email is not None,
            args.no_multiappend, args.sync_passes is not None,
            args.update_source_password)):
        parser.error("Destination deduplication cannot be combined with migration, "
                     "source deletion, backups, or transfer tuning")
    if args.parallel is not None:
        if not args.quarantine_duplicates:
            parser.error("--parallel applies to --quarantine-duplicates, not the read-only scan")
        try:
            choose_transfer_strategy(settings, parallel=args.parallel, multiappend_available=False)
        except ConfigurationError as error:
            parser.error(str(error))
    if args.quarantine_duplicates:
        if args.confirm_destination_email is None or args.confirm_destination_email.casefold() != settings.destination.email.casefold():
            parser.error("Quarantine requires --confirm-destination-email exactly matching the destination")
    elif args.confirm_destination_email is not None:
        parser.error("--confirm-destination-email only applies with --quarantine-duplicates")
    destination_report_directory = args.report_dir or (
        default_ledger_path(args.config, settings,
                            installation_directory=_find_install_dir()).parent / 'reports'
    )
    return run_destination_deduplication(settings, args, destination_report_directory)


def _dry_run(settings: Settings, source, target) -> None:
    destination_folders = target.list_folders()
    separator = extract_delimiter(destination_folders)
    policy = source_policy(settings.source.provider)
    for source_folder, destination, _source_info in iter_migratable_folders(
        source, destination_folders, separator, policy,
        target_provider=settings.destination.provider,
        gmail_all_mail=settings.gmail_all_mail,
    ):
        source.select_folder(source_folder, readonly=True)
        print(f"{source_folder!r} -> {destination!r}: {len(source.search([IMAP_SEARCH_ALL]))} messages")
    print("Dry run complete. No folders created and no messages copied.")


def main(argv: list[str] | None = None) -> int:
    parser = make_parser()
    args = parser.parse_args(argv)
    if args.init_config:
        return _run_init_config(args, parser)
    if args.inspect_quarantine and any((
        args.dedupe_destination, args.quarantine_duplicates,
        args.confirm_destination_email is not None, args.delete_after_copy,
        args.confirm_source_email is not None, args.verify, args.repair_missing,
        args.dry_run, args.preflight, args.check_connections,
        args.backup_eml is not None, args.backup_only, args.parallel is not None,
        args.limit is not None, args.forget_source_password, args.update_source_password,
    )):
        parser.error("--inspect-quarantine is read-only and cannot be combined with other operations")
    if (args.quarantine_duplicates or args.confirm_destination_email) and not args.dedupe_destination:
        parser.error("--quarantine-duplicates and --confirm-destination-email require --dedupe-destination")
    if args.backup_only and not args.backup_eml:
        parser.error('--backup-only requires --backup-eml PATH')
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be greater than zero")
    if args.limit is not None and args.limit > 10_000_000:
        parser.error("--limit exceeds maximum safe value (10,000,000)")
    if args.sync_passes is not None and not 1 <= args.sync_passes <= 5:
        parser.error("--sync-passes must be between 1 and 5")
    try:
        mode = resolve_mode(args)
    except ConfigurationError as error:
        parser.error(str(error))
    if mode not in (ExecutionMode.MIGRATE, ExecutionMode.REPAIR) and args.limit is not None:
        parser.error("--limit is only valid during migration or repair")
    if not args.config.is_file():
        parser.error(f"Config file not found: {args.config}. Create a profile with --init-config or specify --config <path>.")
    settings = Settings.from_file(args.config, shared_app_path=args.shared_app)
    if args.inspect_quarantine:
        return run_quarantine_inspection(settings)
    if mode == ExecutionMode.DEDUPE_DESTINATION:
        return _run_deduplication(settings, args, parser)
    if any((args.update_source_password, args.forget_source_password)) and settings.source.auth != "password":
        parser.error("Source password options require source.auth='password' (not OAuth)")
    if mode == ExecutionMode.FORGET_PASSWORD:
        return _run_forget_password(settings, args, parser)
    delete_mode = args.delete_after_copy or settings.delete_after_copy
    if delete_mode:
        _validate_delete_mode(settings, args, parser, mode)
    try:
        initial_strategy = choose_transfer_strategy(
            settings, parallel=args.parallel, multiappend_available=False,
            disable_multiappend=args.no_multiappend,
        )
    except ConfigurationError as error:
        parser.error(str(error))
    workers = initial_strategy.workers
    adaptive = initial_strategy.adaptive
    project_root = _find_install_dir()
    ledger_path = args.ledger or default_ledger_path(
        args.config, settings, installation_directory=project_root,
    )
    progress = ConsoleProgress()
    progress.stage("Starting migration; live progress is always enabled")
    _print_migration_info(settings, delete_mode)

    with migration_lock(settings):
        source_auth = build_authenticator(
            settings.source,
            use_saved_password=True,
            save_password=True,
            update_password=args.update_source_password,
        )
        dest_auth = build_authenticator(settings.destination, **_destination_auth_kwargs(settings))
        source = target = ledger = None
        index_store = None
        source_trash = None
        report = MigrationReport(source=settings.source.email, destination=settings.destination.email)
        report_directory = args.report_dir or (ledger_path.parent / 'reports')
        logger = configure_file_logging(report_directory)
        logger.info('Migration started; mode=%s; delete_mode=%s; workers=%s; adaptive=%s',
                    mode.value, delete_mode, workers, adaptive)
        try:
            if mode not in (ExecutionMode.CONNECTIONS, ExecutionMode.PREFLIGHT, ExecutionMode.PREVIEW):
                mkdir_private(ledger_path.parent, parents=True, exist_ok=True)
                _probe = ledger_path.parent / f'.mail-migrator-write-probe-{os.getpid()}'
                try:
                    _probe.write_text('probe', encoding='utf-8')
                    _probe.unlink(missing_ok=True)
                except OSError as _probe_err:
                    raise ConfigurationError(
                        f"Ledger directory {ledger_path.parent} is not writable: {_probe_err}"
                    ) from _probe_err
                print(f"Progress database: {ledger_path}")
                ledger = CopyLedger(ledger_path)
                index_cache_path = ledger_path.parent / "index_cache.db"
                index_store = IndexStore(index_cache_path)
                try:
                    ledger.bind_scope(settings)
                except DestinationBindingError as error:
                    raise ConfigurationError(
                        f"{error}. Use a separate --ledger path or manually reconcile."
                    ) from error
                progress.journal(ledger.transfer_states(settings))
            progress.stage("Connecting to source IMAP mailbox")
            source = ReconnectingSession(
                connect(settings.source, source_auth, purpose="SOURCE"),
                settings.source, source_auth,
                reconnect_purpose="SOURCE reconnect",
            )
            if args.backup_eml is not None:
                report, exit_code = run_backup(settings, source, args.backup_eml, progress)
                if args.backup_only:
                    return exit_code
            progress.stage("Connecting to destination IMAP mailbox")
            target = ReconnectingSession(
                connect(settings.destination, dest_auth, purpose="DESTINATION"),
                settings.destination, dest_auth,
            )
            print("Both IMAP connections established.")
            if delete_mode:
                source_trash = preflight_source_cleanup(settings, source)
            if mode != ExecutionMode.CONNECTIONS:
                progress.stage("Automatic read-only preflight: validating folder mappings and local space")
                preflight = run_preflight(settings, source, target, ledger_path.parent)
                print(f"[Preflight] {preflight.selectable_folder_count} selectable source folders; "
                      f"{preflight.destination_folder_count} destination folders; "
                      f"{preflight.free_disk_bytes / BYTES_PER_GIB:.2f} GiB free locally")
                for warning in preflight.warnings:
                    print(f"[Preflight warning] {warning}")
            if mode == ExecutionMode.PREFLIGHT:
                print("Preflight passed. No messages were changed.")
                return 0
            if mode == ExecutionMode.CONNECTIONS:
                print("Connection check complete. No mail was copied.")
                return 0
            if mode == ExecutionMode.PREVIEW:
                _dry_run(settings, source, target)
                return 0
            report, exit_code = _dispatch_mode(
                mode, settings, args, ledger, source, target, source_trash,
                delete_mode, progress, dest_auth, index_store=index_store,
            )
            return exit_code
        finally:
            try:
                progress.finish(ledger.transfer_states(settings) if ledger is not None else None)
            except Exception as progress_error:
                logger.warning("Could not report last transfer journal states: %s", progress_error)
            for session in (source, target):
                if session is not None:
                    try:
                        session.logout()
                    except Exception as logout_error:
                        logger.debug("Session logout failed: %s", logout_error)
            if ledger is not None:
                try:
                    ledger.close()
                except Exception as close_error:
                    logger.warning("Could not close ledger: %s", close_error)
            if index_store is not None:
                try:
                    index_store.close()
                except Exception:
                    pass
            if report.finished_at is None:
                report.finish('failed')
            try:
                json_path, csv_path = report.save(report_directory)
                print(f"Report: {json_path} ({csv_path.name})")
                logger.info('Migration finished; status=%s; uploaded=%s', report.status, report.uploaded)
            except OSError as error:
                print(f'Unable to write report: {error}', file=sys.stderr)


def _run_init_config(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Create example config file."""
    if args.init_config.exists():
        parser.error(f'Config already exists: {args.init_config}')
    template = {
        'schema_version': 1,
        'source': {'provider': 'generic', 'email': 'old@example.com',
                   'host': 'imap.old-provider.example', 'port': 993, 'auth': 'password'},
        'destination': {'provider': 'outlook', 'email': 'new@outlook.com',
                        'auth': 'microsoft_oauth'},
        'batch_size': 25, 'deduplicate_existing': True,
        'gmail_all_mail': True, 'delete_after_copy': False,
    }
    import json
    args.init_config.parent.mkdir(parents=True, exist_ok=True)
    args.init_config.write_text(json.dumps(template, indent=2) + '\n', encoding='utf-8')
    print(f'Created example profile: {args.init_config}')
    return 0


def _run_forget_password(settings: Settings, args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Forget saved source password."""
    if any((args.delete_after_copy, args.confirm_source_email,
            args.limit is not None, args.check_connections, args.dry_run,
            args.parallel is not None, args.no_multiappend)):
        parser.error("--forget-source-password cannot be combined with migration or deletion options")
    store = system_password_store(required=True)
    removed = store.delete(settings.source)
    print(f"{'Removed' if removed else 'No'} saved source password for {settings.source.email}"
          f"{' from the system credential store.' if removed else ' found.'}")
    return 0


def _validate_delete_mode(settings: Settings, args: argparse.Namespace, parser: argparse.ArgumentParser, mode: ExecutionMode) -> None:
    """Validate delete mode arguments."""
    if args.sync_passes is not None:
        parser.error("Source cleanup cannot override the automatic quiet-pass synchronisation policy")
    if args.limit is not None:
        parser.error("Source cleanup requires a full migration; do not use --limit")
    if mode != ExecutionMode.MIGRATE:
        parser.error("Source cleanup requires the normal migration mode")
    if args.confirm_source_email is None or args.confirm_source_email.casefold() != settings.source.email.casefold():
        parser.error("Source cleanup requires --confirm-source-email matching the configured source exactly")
    if settings.source.provider == Provider.GMAIL or settings.source.host.casefold() == "imap.gmail.com":
        parser.error("Automatic deletion is not available for Gmail sources: overlapping labels require provider-specific cleanup")


def _print_migration_info(settings: Settings, delete_mode: bool) -> None:
    """Print migration configuration info."""
    print(f"Source:      {settings.source.email} ({settings.source.provider}: {settings.source.host})")
    print(f"Destination: {settings.destination.email} ({settings.destination.provider}: {settings.destination.host})")
    if delete_mode:
        print("Mode: COPY all mail; verify destination; then MOVE verified source messages to Trash")
        print("WARNING: Source Trash may auto-purge; keep an independent backup before using this option.")
    else:
        print("Mode: READ-ONLY source, COPY to destination; preserve native folders")
    if settings.source.provider == Provider.GMAIL:
        print("Gmail source: process All Mail last; ignore Starred/Important virtual views")


def _dispatch_mode(
    mode: ExecutionMode,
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
    """Dispatch to the appropriate mode handler and return (report, exit_code)."""
    if mode == ExecutionMode.AUDIT:
        return run_audit(settings, ledger, source, target, progress, index_store=index_store)
    if mode == ExecutionMode.REPAIR:
        return run_repair(settings, ledger, source, target, progress, limit=args.limit, index_store=index_store)
    if mode == ExecutionMode.MIGRATE:
        return run_migration(settings, args, ledger, source, target, source_trash, delete_mode, progress, dest_auth, index_store=index_store)
    raise ValueError(f"Unexpected mode: {mode}")  # Forward-compatibility guard for new ExecutionMode values


def entrypoint() -> None:
    def _handle_sigterm(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Stopped. Completed copies remain in the journal; rerun safely.", file=sys.stderr)
        raise SystemExit(EXIT_INTERRUPT) from None
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print(f"Migration stopped: {exc}", file=sys.stderr)
        print("Any completed copies and confirmed source MOVEs remain recorded. "
              "Check both mailboxes and rerun safely.", file=sys.stderr)
        raise SystemExit(1) from None
