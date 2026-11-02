"""Regression tests for CLI progress, including skipped and already-imported mail."""
from __future__ import annotations

from io import StringIO

import pytest

from fakes import Item, Mailbox, mail
from mail_migrator.audit import audit_mailboxes
from mail_migrator.backup import backup_source
from mail_migrator.cli import make_parser
from mail_migrator.config import MailboxSettings, Settings
from mail_migrator.engine import migrate
from mail_migrator.ledger import CopyLedger
from mail_migrator.progress import ConsoleProgress


def settings(*, source_provider: str = 'standard') -> Settings:
    return Settings(
        source=MailboxSettings('old@example.org', source_provider, 'imap.old.test', 993, 'password'),
        destination=MailboxSettings('new@example.org', 'standard', 'imap.new.test', 993, 'password'),
        batch_size=2,
    )


def mailboxes():
    source = Mailbox(is_source=True, folders=[((), b'/', 'INBOX'), ((), b'/', 'Private')])
    source.messages['INBOX'][1] = Item(mail('hello'))
    source.messages['INBOX'][2] = Item(mail('later'))
    destination = Mailbox(is_source=False, folders=[((b'\\Inbox',), b'/', 'INBOX')])
    # A message delivered via forwarding prior to migration.
    destination.messages['INBOX'][3] = Item(b'Received: relay\r\n' + mail('hello'))
    return source, destination


def test_progress_reports_each_batch_and_resumed_folders(tmp_path):
    cfg = settings()
    source, destination = mailboxes()
    output = StringIO()
    progress = ConsoleProgress(output=output)
    with CopyLedger(tmp_path / 'journal.sqlite') as ledger:
        progress.journal(ledger.transfer_states(cfg))
        assert migrate(cfg, ledger, source, destination, progress=progress) == (1, 0)
        assert migrate(cfg, ledger, source, destination, progress=progress) == (0, 2)
        progress.finish(ledger.transfer_states(cfg))
    console = output.getvalue()
    assert '[Resume] No existing transfer states' in console
    assert '[Folder] ' in console
    assert '[Batch 1] Checking 2 messages' in console
    assert 'uploaded 1' in console
    assert 'already in destination 1' in console
    assert "[Folder processed] 'Private': 0/0" in console
    assert '2 previously recorded' in console
    assert '[Elapsed]' in console


def test_progress_with_limit_never_claims_whole_folder_finished(tmp_path):
    cfg = settings()
    source, destination = mailboxes()
    destination.messages["INBOX"].clear()
    output = StringIO()
    progress = ConsoleProgress(output=output)
    with CopyLedger(tmp_path / 'journal.sqlite') as ledger:
        assert migrate(cfg, ledger, source, destination, progress=progress, limit=1) == (1, 0)
    assert '[Folder paused/incomplete]' in output.getvalue()


def test_audit_emits_batch_progress(tmp_path):
    cfg = settings()
    source, destination = mailboxes()
    output = StringIO()
    progress = ConsoleProgress(output=output)
    with CopyLedger(tmp_path / 'journal.sqlite') as ledger:
        migrate(cfg, ledger, source, destination)
        audit = audit_mailboxes(cfg, ledger, source, destination, progress=progress)
    assert audit.missing == 0
    assert "[Audit] 'INBOX': 2/2 (100%)" in output.getvalue()


def test_backup_emits_progress_for_every_folder(tmp_path):
    cfg = settings()
    source, _destination = mailboxes()
    output = StringIO()
    results = backup_source(cfg, source, tmp_path / 'backup', progress=ConsoleProgress(output=output))
    assert results.files_written == 2
    assert "[Backup] 'INBOX': 2/2 (100%)" in output.getvalue()
    assert "[Backup] 'Private': 0/0 (100%)" in output.getvalue()


def test_progress_is_automatic_and_old_command_removed():
    parser = make_parser()
    assert '--progress' not in parser.format_help()
    with pytest.raises(SystemExit):
        parser.parse_args(['--progress'])


def test_reporter_refuses_double_counted_message():
    progress = ConsoleProgress(output=StringIO())
    progress.folder_started('INBOX', 'INBOX', 1, 0)
    with pytest.raises(ValueError):
        progress.batch_done(processed=1, uploaded=1, already_present=1,
                            source_duplicates=0, uploaded_bytes=10)


def test_normal_cli_run_streams_progress_without_separate_command(tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext
    import json
    from mail_migrator import cli

    cfg = settings()
    source, destination = mailboxes()
    profile = tmp_path / 'profile.json'
    profile.write_text(json.dumps({
        'source': {'provider': 'standard', 'email': cfg.source.email,
                   'host': cfg.source.host, 'auth': 'password'},
        'destination': {'provider': 'standard', 'email': cfg.destination.email,
                        'host': cfg.destination.host, 'auth': 'password'},
        'batch_size': 2,
    }), encoding='utf-8')
    from mail_migrator import cli_handlers
    monkeypatch.setattr(cli, 'build_authenticator', lambda *_args, **_kwargs: object())
    monkeypatch.setattr(cli, 'connect', lambda *_args, purpose: source if purpose == 'SOURCE' else destination)
    monkeypatch.setattr(cli, 'migration_lock', lambda _settings: nullcontext())
    monkeypatch.setattr(cli_handlers, 'supports_multiappend', lambda _target: False)
    code = cli.main([
        '--config', str(profile), '--ledger', str(tmp_path / 'journal.sqlite'),
        '--report-dir', str(tmp_path / 'reports'), '--parallel', '1', '--sync-passes', '1',
    ])
    assert code == 0
    displayed = capsys.readouterr().out
    assert '[Stage] Starting migration; live progress is always enabled' in displayed
    assert '[Sync] Pass 1/1' in displayed
    assert '[Resume]' in displayed
    assert '[Batch 1 done]' in displayed
    assert '[Folder processed]' in displayed
    assert '[Sync summary]' in displayed
    assert '[Elapsed]' in displayed
    assert (tmp_path / 'journal.sqlite').is_file()
    assert list((tmp_path / 'reports').glob('*.json'))
