"""Regression cases for folders invisible to IMAP LIST and unverified MOVE acknowledgements."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

import pytest

from mail_migrator import cli
from mail_migrator.dedupe import (
    QUARANTINE_ROOT,
    inspect_quarantine,
    quarantine_duplicates,
    save_duplicate_report,
)
from tests.fakes import mail
from tests.test_destination_dedupe import DestinationMailbox, _put, _scan


def _duplicate_mailbox() -> DestinationMailbox:
    client = DestinationMailbox()
    client.allow_move = True
    _put(client, "INBOX", 101, mail("a"))
    _put(client, "INBOX", 102, mail("a"))
    _put(client, "INBOX", 103, mail("a"))
    return client



def test_quarantine_verifies_new_uid_content_not_just_move_reply():
    client = _duplicate_mailbox()
    report = _scan(client)
    quarantine_duplicates(client, report, provider="outlook")
    assert report.quarantined == 2
    assert report.verified_quarantined == 2
    assert sorted(client.messages["INBOX"]) == [101]
    assert len(client.messages[f"{QUARANTINE_ROOT} - INBOX"]) == 2


def test_create_acknowledged_but_folder_not_advertised_aborts_before_move():
    class InvisibleFolder(DestinationMailbox):
        def list_folders(self):
            return [(flags, sep, name) for flags, sep, name in super().list_folders()
                    if not name.startswith(QUARANTINE_ROOT)]

    client = InvisibleFolder()
    client.allow_move = True
    _put(client, "INBOX", 101, mail("a"))
    _put(client, "INBOX", 102, mail("a"))
    report = _scan(client)
    with pytest.raises(RuntimeError, match="not returned by IMAP LIST"):
        quarantine_duplicates(client, report, provider="outlook")
    assert not client.moves
    assert len(client.messages["INBOX"]) == 2


def test_move_acknowledged_without_target_content_never_claims_verified():
    class DiscardingMove(DestinationMailbox):
        def move(self, uids, target):
            assert self.selected is not None
            for uid in uids:
                self.messages[self.selected].pop(uid)
                self.moves.append((self.selected, uid, target))

    client = DiscardingMove()
    client.allow_move = True
    _put(client, "INBOX", 101, mail("a"))
    _put(client, "INBOX", 102, mail("a"))
    report = _scan(client)
    with pytest.raises(RuntimeError, match="not independently visible"):
        quarantine_duplicates(client, report, provider="outlook")
    assert report.quarantined == 1
    assert report.verified_quarantined == 0
    assert len(client.moves) == 1


def test_readonly_inspection_reconciles_older_quarantine_report(tmp_path: Path):
    client = _duplicate_mailbox()
    report = _scan(client)
    quarantine_duplicates(client, report, provider="outlook")
    save_duplicate_report(report, tmp_path)
    original_moves = list(client.moves)

    assert inspect_quarantine(client) is True
    assert client.moves == original_moves

    client.messages[f"{QUARANTINE_ROOT} - INBOX"].clear()
    assert inspect_quarantine(client) is False
    assert client.moves == original_moves


def test_inspection_command_does_not_connect_to_source(tmp_path: Path, monkeypatch):
    from mail_migrator.config import Settings
    from mail_migrator import cli_handlers
    config = tmp_path / 'config.json'
    config.write_text('''{
      "source":{"provider":"standard", "email":"source@example.test", "host":"imap.source.test"},
      "destination":{"provider":"standard", "email":"new@outlook.com", "host":"outlook.office365.com"}
    }''')
    settings = Settings.from_file(config)
    client = _duplicate_mailbox()
    called = []
    client.logout = lambda: None
    monkeypatch.setattr(cli_handlers, 'build_authenticator', lambda *_a, **_kw: object())
    monkeypatch.setattr(cli_handlers, 'migration_lock', lambda *_a: nullcontext())

    def connect(mailbox, _auth, *, purpose):
        called.append((mailbox.email, purpose))
        return client

    monkeypatch.setattr(cli_handlers, 'connect', connect)
    assert cli_handlers.run_quarantine_inspection(settings) == 3
    assert called == [('new@outlook.com', 'DESTINATION quarantine inspection')]


def test_inspect_quarantine_refuses_combination_with_cleanup(tmp_path: Path):
    config = tmp_path / 'config.json'
    config.write_text('''{
      "source":{"provider":"standard", "email":"source@example.test", "host":"imap.source.test"},
      "destination":{"provider":"standard", "email":"new@outlook.com", "host":"outlook.office365.com"}
    }''')
    with pytest.raises(SystemExit):
        cli.main(['--config', str(config), '--inspect-quarantine', '--quarantine-duplicates'])
