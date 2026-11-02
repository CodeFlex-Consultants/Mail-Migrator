"""Behavioural tests for safe, bounded destination duplicate quarantine."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
import json
from threading import Lock
import time

import pytest

from fakes import mail
from mail_migrator import cli
from mail_migrator.dedupe import quarantine_duplicates, scan_destination
from test_destination_dedupe import DestinationMailbox, _put


class SharedQuarantineServer:
    """Each fake client has its own SELECT state but shares a mailbox backend."""

    def __init__(self, *, count: int = 13, failure_uid: int | None = None) -> None:
        self.main = DestinationMailbox()
        self.main.allow_move = True
        for uid in range(1, count + 1):
            _put(self.main, 'INBOX', uid, mail('identical'))
        self.lock = Lock()
        self.active_moves = 0
        self.peak_moves = 0
        self.clients: list[DestinationMailbox] = []
        self.failure_uid = failure_uid
        self.failed_uids: list[int] = []

    def client(self) -> DestinationMailbox:
        backend = self

        class IndependentSession(DestinationMailbox):
            def move(self, uids, folder):
                with backend.lock:
                    backend.active_moves += 1
                    backend.peak_moves = max(backend.active_moves, backend.peak_moves)
                try:
                    time.sleep(0.015)
                    with backend.lock:
                        super().move(uids, folder)
                        if backend.failure_uid in uids:
                            backend.failed_uids.extend(uids)
                            raise ConnectionResetError('MOVE completed before connection dropped')
                finally:
                    with backend.lock:
                        backend.active_moves -= 1

        session = IndependentSession(self.main.folders)
        session.allow_move = True
        session.messages = self.main.messages
        session.folders = self.main.folders
        session.flags_by_uid = self.main.flags_by_uid
        session.moves = self.main.moves
        session.logout = lambda: None
        self.clients.append(session)
        return session


def _report(server: SharedQuarantineServer):
    return scan_destination(server.main, email='new@outlook.com',
                            host='outlook.office365.com', provider='outlook')


def test_quarantine_uses_independent_sessions_and_parallel_moves():
    backend = SharedQuarantineServer(count=13)
    report = _report(backend)
    quarantine_duplicates(backend.main, report, provider='outlook', workers=4,
                          connection_factory=backend.client, progress_interval=5)
    assert backend.peak_moves >= 2
    assert len(backend.clients) >= 2
    assert len(backend.clients) <= 4
    assert report.quarantined == 12
    assert sorted(backend.main.messages['INBOX']) == [1]
    assert len(backend.main.messages['Mail Migrator Duplicates - INBOX']) == 12
    assert not _report(backend).groups


def test_quarantine_failed_move_stops_new_scheduling_and_does_not_retry():
    backend = SharedQuarantineServer(count=20, failure_uid=2)
    report = _report(backend)
    with pytest.raises(RuntimeError, match='re-scan'):
        quarantine_duplicates(backend.main, report, provider='outlook', workers=3,
                              connection_factory=backend.client, progress_interval=50)
    assert backend.failed_uids == [2]
    assert len(backend.main.moves) < 19
    assert report.quarantined == len(backend.main.moves) - 1
    # Restart with a fresh scan: already quarantined messages are excluded.
    backend.failure_uid = None
    second_report = _report(backend)
    quarantine_duplicates(backend.main, second_report, provider='outlook',
                          workers=3, connection_factory=backend.client)
    assert sorted(backend.main.messages['INBOX']) == [1]
    assert len(backend.main.messages['Mail Migrator Duplicates - INBOX']) == 19


def test_quarantine_worker_limit_enforced_before_mutation():
    backend = SharedQuarantineServer(count=3)
    report = _report(backend)
    with pytest.raises(ValueError, match='between 1 and 10'):
        quarantine_duplicates(backend.main, report, provider='outlook', workers=11,
                              connection_factory=backend.client)
    with pytest.raises(ValueError, match='independent'):
        quarantine_duplicates(backend.main, report, provider='outlook', workers=2)
    assert not backend.main.moves


def test_cli_allows_dedupe_parallel_override(tmp_path: Path, monkeypatch):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({
        'source': {'provider': 'standard', 'email': 'old@example.net', 'host': 'imap.old.test'},
        'destination': {'provider': 'standard', 'email': 'new@example.net', 'host': 'imap.new.test'},
    }))
    captured = []
    monkeypatch.setattr(cli, 'run_destination_deduplication',
                        lambda _settings, args, _reports: captured.append(args.parallel) or 0)
    assert cli.main(['--config', str(config), '--dedupe-destination', '--quarantine-duplicates',
                     '--confirm-destination-email', 'new@example.net', '--parallel', '10']) == 0
    assert captured == ['10']
    with pytest.raises(SystemExit):
        cli.main(['--config', str(config), '--dedupe-destination', '--parallel', '10'])
    with pytest.raises(SystemExit):
        cli.main(['--config', str(config), '--dedupe-destination', '--quarantine-duplicates',
                  '--confirm-destination-email', 'new@example.net', '--parallel', '11'])
    with pytest.raises(SystemExit):
        cli.main(['--config', str(config), '--dedupe-destination', '--quarantine-duplicates',
                  '--confirm-destination-email', 'new@example.net', '--parallel', 'invalid'])


def test_runner_passes_parallel_workers_to_quarantine(tmp_path: Path, monkeypatch):
    from mail_migrator.config import Settings
    from mail_migrator import cli_handlers

    config = tmp_path / 'config.json'
    config.write_text(json.dumps({
        'source': {'provider': 'standard', 'email': 'old@example.net', 'host': 'imap.old.test'},
        'destination': {'provider': 'standard', 'email': 'new@example.net', 'host': 'imap.new.test'},
    }))
    settings = Settings.from_file(config)
    backend = SharedQuarantineServer(count=3)
    backend.main.logout = lambda: None
    connect_calls: list[str] = []
    captured = []
    monkeypatch.setattr(cli_handlers, 'migration_lock', lambda _: nullcontext())
    monkeypatch.setattr(cli_handlers, 'build_authenticator', lambda *_args, **_kwargs: object())

    def connect_destination(_settings, _authentication, *, purpose):
        connect_calls.append(purpose)
        return backend.main if purpose == 'DESTINATION deduplication' else backend.client()

    monkeypatch.setattr(cli_handlers, 'connect', connect_destination)
    actual_quarantine = cli_handlers.quarantine_duplicates

    def capture_quarantine(client, report, **kwargs):
        captured.append((kwargs['workers'], kwargs['adaptive']))
        return actual_quarantine(client, report, **kwargs)

    monkeypatch.setattr(cli_handlers, 'quarantine_duplicates', capture_quarantine)
    args = cli.make_parser().parse_args([
        '--dedupe-destination', '--quarantine-duplicates',
        '--confirm-destination-email', settings.destination.email, '--parallel', '4',
    ])
    from mail_migrator import cli_handlers
    assert cli_handlers.run_destination_deduplication(settings, args, tmp_path / 'reports') == 0
    assert captured == [(4, False)]
    assert connect_calls.count('DESTINATION deduplication') == 1
    assert len(connect_calls) >= 2
    assert backend.main.messages['INBOX'].keys() == {1}
    report_files = list((tmp_path / 'reports').glob('*.json'))
    assert len(report_files) == 1
    assert json.loads(report_files[0].read_text())['quarantined'] == 2
