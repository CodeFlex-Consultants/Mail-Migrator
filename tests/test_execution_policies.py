"""Regression tests for v3.0.2 automatic policies and safety invariants."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
import json

import pytest

from fakes import Item, Mailbox, mail
from mail_migrator import cli
from mail_migrator.audit import reconcile_uncertain_uploads
from mail_migrator.config import MailboxSettings, Settings
from mail_migrator.execution import (AdaptiveBatchSizer, AutomaticSync, ExecutionMode,
                                     choose_transfer_strategy, resolve_mode)
from mail_migrator.types import TransferState
from mail_migrator.ledger import CopyLedger
from mail_migrator.preflight import run_preflight
from mail_migrator.exceptions import ConfigurationError


def settings() -> Settings:
    return Settings(
        source=MailboxSettings('source@example.org', 'standard', 'imap.source.example', 993, 'password'),
        destination=MailboxSettings('target@example.org', 'standard', 'imap.target.example', 993, 'password'),
        batch_size=2,
    )


@pytest.mark.parametrize('server_multiappend,override,expected', [
    (False, None, ('parallel', 10, True)),
    (True, None, ('multiappend', 1, False)),
    (True, 'auto', ('multiappend', 1, False)),
    (True, '5', ('parallel', 5, False)),
    (False, '1', ('sequential', 1, False)),
])
def test_automatic_strategy(server_multiappend, override, expected):
    strategy = choose_transfer_strategy(settings(), parallel=override,
                                        multiappend_available=server_multiappend)
    assert (strategy.kind, strategy.workers, strategy.adaptive) == expected


def test_troubleshooting_override_disables_multiappend():
    strategy = choose_transfer_strategy(settings(), parallel=None,
                                        multiappend_available=True, disable_multiappend=True)
    assert (strategy.kind, strategy.workers, strategy.adaptive) == ('parallel', 10, True)


@pytest.mark.parametrize('bad_value', ['0', '11', 'banana'])
def test_invalid_worker_override_rejected(bad_value):
    with pytest.raises(ConfigurationError, match='parallel'):
        choose_transfer_strategy(settings(), parallel=bad_value, multiappend_available=False)


def test_gmail_destination_always_uses_serialised_label_operations():
    cfg = settings()
    from dataclasses import replace
    gmail = replace(cfg, destination=MailboxSettings('target@gmail.com', 'gmail', 'imap.gmail.com', 993, 'password'))
    assert choose_transfer_strategy(gmail, parallel='10', multiappend_available=True).kind == 'gmail'


def test_automatic_sync_requires_quiet_pass_and_has_bounded_limit():
    sync = AutomaticSync(max_passes=5)
    assert sync.record_pass(4)
    assert sync.record_pass(2)
    assert not sync.record_pass(0)
    assert sync.quiescent
    assert sync.completed == 3

    busy = AutomaticSync(max_passes=5)
    for _ in range(4):
        assert busy.record_pass(1)
    assert not busy.record_pass(1)
    assert busy.exhausted


def test_batch_sizer_fits_payload_budget_and_is_bounded():
    sizer = AdaptiveBatchSizer(25, target_bytes=1000)
    sizer.observe(message_count=25, total_bytes=250000)
    assert sizer.current == 12
    sizer.observe(message_count=12, total_bytes=240000)
    assert sizer.current == 6
    sizer.observe(message_count=6, total_bytes=6)
    assert 1 <= sizer.current <= 100


def test_conflicting_modes_rejected_before_authentication():
    parser = cli.make_parser()
    args = parser.parse_args(['--verify', '--repair-missing'])
    with pytest.raises(ConfigurationError, match='Conflicting'):
        resolve_mode(args)
    assert resolve_mode(parser.parse_args([])) == ExecutionMode.MIGRATE
    with pytest.raises(SystemExit):
        cli.main(['--verify', '--repair-missing'])


def test_preflight_never_creates_destination_folders(tmp_path):
    cfg = settings()
    source = Mailbox(is_source=True, folders=[((), b'/', 'Custom/New')])
    target = Mailbox(is_source=False, folders=[((), b'/', 'INBOX')])
    result = run_preflight(cfg, source, target, tmp_path)
    assert result.selectable_folder_count == 1
    assert 'Custom/New' not in target.messages


def test_reconciles_successful_upload_with_lost_acknowledgement(tmp_path):
    cfg = settings()
    source = Mailbox(is_source=True, folders=[((), b'/', 'INBOX')])
    target = Mailbox(is_source=False, folders=[((), b'/', 'INBOX')])
    raw = mail('same')
    source.messages['INBOX'][4] = Item(raw)
    target.messages['INBOX'][8] = Item(raw)
    with CopyLedger(tmp_path / 'journal.sqlite') as ledger:
        ledger.record(cfg, 'INBOX', 321, 4, 'INBOX')
        ledger.record_upload_state(cfg, 'INBOX', 321, 4, 'INBOX', TransferState.ACKNOWLEDGED)
        result = reconcile_uncertain_uploads(cfg, ledger, source, target)
        assert (result.verified, result.released_for_retry, result.unresolved) == (1, 0, 0)
        assert ledger.transfer_states(cfg)['verified'] == 1
        assert ledger.copied_uids(cfg, 'INBOX', 321, 'INBOX') == {4}


def test_missing_uncertain_copy_can_be_retried_without_touching_source(tmp_path):
    cfg = settings()
    source = Mailbox(is_source=True, folders=[((), b'/', 'INBOX')])
    target = Mailbox(is_source=False, folders=[((), b'/', 'INBOX')])
    source.messages['INBOX'][4] = Item(mail('lost'))
    with CopyLedger(tmp_path / 'journal.sqlite') as ledger:
        ledger.record(cfg, 'INBOX', 321, 4, 'INBOX')
        ledger.record_upload_state(cfg, 'INBOX', 321, 4, 'INBOX', TransferState.ACKNOWLEDGED)
        result = reconcile_uncertain_uploads(cfg, ledger, source, target)
        assert result.released_for_retry == 1
        assert ledger.copied_uids(cfg, 'INBOX', 321, 'INBOX') == set()
        assert source.messages['INBOX'][4].data == mail('lost')


def test_normal_cli_automatically_preflights_and_syncs_to_quiet_pass(tmp_path, monkeypatch, capsys):
    cfg = settings()
    config = tmp_path / 'accounts.json'
    config.write_text(json.dumps({
        'source': {'provider': 'standard', 'email': cfg.source.email, 'host': cfg.source.host},
        'destination': {'provider': 'standard', 'email': cfg.destination.email, 'host': cfg.destination.host},
        'batch_size': 2,
    }))
    source = Mailbox(is_source=True, folders=[((), b'/', 'INBOX')])
    target = Mailbox(is_source=False, folders=[((), b'/', 'INBOX')])
    transfers = iter([(2, 0), (1, 0), (0, 0)])
    calls = []
    monkeypatch.setattr(cli, 'build_authenticator', lambda *_a, **_kw: object())
    monkeypatch.setattr(cli, 'connect', lambda *_a, purpose: source if purpose == 'SOURCE' else target)
    monkeypatch.setattr(cli, 'migration_lock', lambda _settings: nullcontext())
    monkeypatch.setattr(cli, 'run_preflight', lambda *_a, **_kw: type('Preflight', (), {
        'selectable_folder_count': 1, 'destination_folder_count': 1,
        'free_disk_bytes': 1_000_000_000, 'warnings': [],
    })())
    from mail_migrator import cli_handlers
    monkeypatch.setattr(cli_handlers, 'supports_multiappend', lambda _target: False)
    monkeypatch.setattr(cli_handlers, 'ParallelUploader', lambda *_a, **_kw: type('Uploader', (), {'close': lambda self: None})())
    monkeypatch.setattr(cli_handlers, 'migrate', lambda *_a, **_kw: (calls.append(1), next(transfers))[1])
    assert cli.main(['--config', str(config), '--ledger', str(tmp_path / 'journal.sqlite'),
                     '--report-dir', str(tmp_path / 'reports')]) == 0
    output = capsys.readouterr().out
    assert len(calls) == 3
    assert '[Preflight]' in output
    assert '[Sync] Pass 3/5' in output
    assert 'Verification: ON' in output
    assert 'adaptive' in output


def test_sync_maximum_stops_source_deletion_when_arrivals_continue(tmp_path, monkeypatch):
    cfg = settings()
    config = tmp_path / 'accounts.json'
    config.write_text(json.dumps({
        'source': {'provider': 'standard', 'email': cfg.source.email, 'host': cfg.source.host},
        'destination': {'provider': 'standard', 'email': cfg.destination.email, 'host': cfg.destination.host},
    }))
    source = Mailbox(is_source=True, folders=[((), b'/', 'INBOX')])
    target = Mailbox(is_source=False, folders=[((), b'/', 'INBOX')])
    monkeypatch.setattr(cli, 'build_authenticator', lambda *_a, **_kw: object())
    monkeypatch.setattr(cli, 'connect', lambda *_a, purpose: source if purpose == 'SOURCE' else target)
    monkeypatch.setattr(cli, 'migration_lock', lambda _settings: nullcontext())
    monkeypatch.setattr(cli, 'preflight_source_cleanup', lambda *_a, **_kw: 'Trash')
    monkeypatch.setattr(cli, 'run_preflight', lambda *_a, **_kw: type('Preflight', (), {
        'selectable_folder_count': 1, 'destination_folder_count': 1,
        'free_disk_bytes': 1_000_000_000, 'warnings': [],
    })())
    from mail_migrator import cli_handlers
    monkeypatch.setattr(cli_handlers, 'supports_multiappend', lambda _target: False)
    monkeypatch.setattr(cli_handlers, 'ParallelUploader', lambda *_a, **_kw: type('Uploader', (), {'close': lambda self: None})())
    monkeypatch.setattr(cli_handlers, 'migrate', lambda *_a, **_kw: (1, 0))
    monkeypatch.setattr(cli_handlers, 'cleanup_verified_source', lambda *_a, **_kw: pytest.fail('cleanup must not run'))
    assert cli.main(['--config', str(config), '--ledger', str(tmp_path / 'journal.sqlite'),
                     '--report-dir', str(tmp_path / 'reports'), '--delete-after-copy',
                     '--confirm-source-email', cfg.source.email]) == 3


def test_source_deletion_cannot_shortcut_quiet_passes(tmp_path):
    config = tmp_path / 'profile.json'
    config.write_text(json.dumps({
        'source': {'provider': 'standard', 'email': 'old@example.org', 'host': 'imap.old.test'},
        'destination': {'provider': 'standard', 'email': 'new@example.org', 'host': 'imap.new.test'},
    }))
    with pytest.raises(SystemExit):
        cli.main(['--config', str(config), '--delete-after-copy',
                  '--confirm-source-email', 'old@example.org', '--sync-passes', '1'])


def test_version_metadata_in_sync():
    from mail_migrator import __version__
    assert __version__ == '1.0.0'
    # The project metadata is checked from the source distribution (editable
    # installs can point to an earlier package in local development).
    import tomllib
    project = tomllib.loads((Path(__file__).resolve().parents[1] / 'pyproject.toml').read_text())
    assert project['project']['version'] == __version__
