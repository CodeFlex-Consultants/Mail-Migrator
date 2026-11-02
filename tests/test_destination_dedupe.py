from __future__ import annotations

import json
from pathlib import Path

import pytest

from fakes import Item, Mailbox, mail
from mail_migrator import cli
from mail_migrator.dedupe import (
    QUARANTINE_ROOT,
    quarantine_duplicates,
    save_duplicate_report,
    scan_destination,
)
from mail_migrator.exceptions import UidValidityError


class DestinationMailbox(Mailbox):
    """IMAP fake with real-looking combined PEEK and FLAGS responses."""

    def __init__(self, folders=None):
        super().__init__(is_source=False, folders=folders or [
            ((b'\\Inbox',), b'/', 'INBOX'),
            ((b'\\Sent',), b'/', 'Sent Items'),
            ((b'\\Trash',), b'/', 'Deleted Items'),
        ])
        self.flags_by_uid: dict[tuple[str, int], tuple[bytes, ...]] = {}
        self.uidvalidity = 321

    def select_folder(self, name, readonly=True):
        super().select_folder(name, readonly=readonly)
        return {b'UIDVALIDITY': self.uidvalidity}

    def fetch(self, uids, fields):
        self.fetch_calls.append(tuple(fields))
        result = {}
        for uid in uids:
            item = self.messages[self.selected][uid]
            values = {}
            if any('HEADER.FIELDS' in field for field in fields):
                values[b'BODY[HEADER.FIELDS (MESSAGE-ID FROM DATE SUBJECT)]'] = (
                    item.data.partition(b'\r\n\r\n')[0] + b'\r\n\r\n'
                )
            if 'BODY.PEEK[]' in fields:
                values[b'BODY[]'] = item.data
            if 'FLAGS' in fields:
                values[b'FLAGS'] = self.flags_by_uid.get((self.selected, uid), (b'\\Seen',))
            result[uid] = values
        return result


def _put(client, folder, uid, msg, flags=(b'\\Seen',)):
    client.messages[folder][uid] = Item(msg)
    client.flags_by_uid[(folder, uid)] = flags


def _scan(client, provider='outlook'):
    return scan_destination(client, email='new@outlook.com', host='outlook.office365.com', provider=provider)


def test_scan_only_recognises_identical_mime_content_and_matching_transport_identity():
    client = DestinationMailbox()
    raw = mail('same')
    forwarded = b'Received: from forwarded.example\r\n' + raw
    _put(client, 'INBOX', 1, raw)
    _put(client, 'INBOX', 2, forwarded)
    _put(client, 'INBOX', 3, mail('same', 'Different body'))
    _put(client, 'INBOX', 4, mail('unique'))
    _put(client, 'Sent Items', 1, raw)
    _put(client, 'Deleted Items', 1, raw)

    result = _scan(client)
    assert result.candidates == 1
    assert result.eligible_candidates == 1
    assert result.groups[0].keeper_uid == 1
    assert result.groups[0].duplicate_uids == [2]
    assert result.messages_scanned == 5
    assert 'Deleted Items' in result.skipped_folders
    # Headers scanned across folders, but full bodies fetched only for candidate signatures.
    assert sum('BODY.PEEK[]' in fields for fields in client.fetch_calls) == 1
    assert not client.moves


def test_messages_in_different_folders_are_not_conflated():
    client = DestinationMailbox()
    _put(client, 'INBOX', 1, mail('m'))
    _put(client, 'Sent Items', 2, mail('m'))
    assert _scan(client).candidates == 0


def test_flag_mismatch_requires_manual_review():
    client = DestinationMailbox()
    _put(client, 'INBOX', 1, mail('m'), (b'\\Seen',))
    _put(client, 'INBOX', 2, mail('m'), ())
    result = _scan(client)
    assert result.candidates == 1
    assert result.eligible_candidates == 0
    assert 'flags differ' in result.groups[0].reason.lower()


def test_quarantine_moves_only_extra_copies_and_never_expunges():
    client = DestinationMailbox()
    client.allow_move = True
    _put(client, 'INBOX', 3, mail('m'))
    _put(client, 'INBOX', 7, mail('m'))
    _put(client, 'INBOX', 9, mail('m'))
    result = _scan(client)
    quarantine_duplicates(client, result, provider='outlook')
    assert sorted(client.messages['INBOX']) == [3]
    assert result.quarantined == 2
    assert all(destination == f'{QUARANTINE_ROOT} - INBOX' for _, _, destination in client.moves)
    assert sorted(client.messages[f'{QUARANTINE_ROOT} - INBOX']) == [1, 2]
    assert _scan(client).candidates == 0


def test_quarantine_refuses_missing_move_capability():
    client = DestinationMailbox()
    _put(client, 'INBOX', 1, mail('m'))
    _put(client, 'INBOX', 2, mail('m'))
    result = _scan(client)
    with pytest.raises(RuntimeError, match='MOVE'):
        quarantine_duplicates(client, result, provider='outlook')
    assert len(client.messages['INBOX']) == 2


def test_quarantine_rechecks_message_after_scan():
    client = DestinationMailbox()
    client.allow_move = True
    _put(client, 'INBOX', 1, mail('m'))
    _put(client, 'INBOX', 2, mail('m'))
    result = _scan(client)
    _put(client, 'INBOX', 2, mail('m', 'Changed after scan'))
    with pytest.raises(RuntimeError, match='changed'):
        quarantine_duplicates(client, result, provider='outlook')
    assert not client.moves


def test_quarantine_rejects_uidvalidity_change():
    client = DestinationMailbox()
    client.allow_move = True
    _put(client, 'INBOX', 1, mail('m'))
    _put(client, 'INBOX', 2, mail('m'))
    result = _scan(client)
    client.uidvalidity = 999
    with pytest.raises(UidValidityError, match='UIDVALIDITY'):
        quarantine_duplicates(client, result, provider='outlook')
    assert not client.moves


def test_gmail_scans_all_mail_only_and_is_read_only():
    client = DestinationMailbox([
        ((b'\\All',), b'/', '[Gmail]/All Mail'),
        ((), b'/', 'Personal'),
    ])
    _put(client, '[Gmail]/All Mail', 1, mail('x'))
    _put(client, '[Gmail]/All Mail', 2, mail('x'))
    _put(client, 'Personal', 9, mail('x'))
    report = _scan(client, 'gmail')
    assert report.folders_scanned == 1
    assert report.candidates == 1
    assert report.eligible_candidates == 0
    with pytest.raises(ValueError, match='Gmail'):
        quarantine_duplicates(client, report, provider='gmail')


def test_report_exports_candidates_for_review(tmp_path):
    client = DestinationMailbox()
    _put(client, 'INBOX', 1, mail('m'))
    _put(client, 'INBOX', 2, mail('m'))
    report = _scan(client)
    json_path, csv_path = save_duplicate_report(report, tmp_path)
    content = json.loads(json_path.read_text())
    assert content['candidates'] == 1
    assert content['groups'][0]['duplicate_uids'] == [2]
    assert 'eligible' in csv_path.read_text(encoding='utf-8-sig')


def _config(tmp_path: Path):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({
        'source': {'provider': 'standard', 'email': 'old@example.org', 'host': 'imap.old.test'},
        'destination': {'provider': 'standard', 'email': 'new@example.org', 'host': 'imap.new.test'},
        'delete_after_copy': True,
    }))
    return config


def test_cli_dedupe_mode_is_isolated_from_source_and_delete_after_copy_config(tmp_path, monkeypatch):
    config = _config(tmp_path)
    calls = []
    monkeypatch.setattr(cli, 'run_destination_deduplication', lambda *args: calls.append(args) or 0)
    assert cli.main(['--config', str(config), '--dedupe-destination']) == 0
    assert len(calls) == 1


def test_cli_requires_confirmation_for_quarantine(tmp_path, monkeypatch):
    config = _config(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(['--config', str(config), '--dedupe-destination', '--quarantine-duplicates'])
    with pytest.raises(SystemExit):
        cli.main(['--config', str(config), '--dedupe-destination', '--quarantine-duplicates',
                  '--confirm-destination-email', 'wrong@example.org'])
    monkeypatch.setattr(cli, 'run_destination_deduplication', lambda *args: 0)
    assert cli.main(['--config', str(config), '--dedupe-destination', '--quarantine-duplicates',
                     '--confirm-destination-email', 'new@example.org']) == 0


def test_dedupe_is_mutually_exclusive_with_other_operations(tmp_path):
    config = _config(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(['--config', str(config), '--dedupe-destination', '--verify'])
    with pytest.raises(SystemExit):
        cli.main(['--config', str(config), '--dedupe-destination', '--delete-after-copy'])


def test_marked_deleted_duplicates_are_reported_but_not_quarantined():
    client = DestinationMailbox()
    _put(client, 'INBOX', 1, mail('m'), (b'\\Deleted',))
    _put(client, 'INBOX', 2, mail('m'), (b'\\Deleted',))
    result = _scan(client)
    assert result.candidates == 1
    assert result.eligible_candidates == 0
    assert 'flags' in result.groups[0].reason.lower()


def test_quarantine_does_not_retry_ambiguous_move():
    client = DestinationMailbox()
    client.allow_move = True
    client.fail_after_move = True
    _put(client, 'INBOX', 1, mail('m'))
    _put(client, 'INBOX', 2, mail('m'))
    result = _scan(client)
    with pytest.raises(ConnectionResetError):
        quarantine_duplicates(client, result, provider='outlook')
    assert len(client.moves) == 1
    assert result.quarantined == 0  # No acknowledgement was received.
    assert len(client.messages['INBOX']) == 1


def test_dedupe_runner_only_connects_destination_and_produces_report(monkeypatch, tmp_path):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from mail_migrator.config import Settings
    from mail_migrator import cli_handlers
    config = _config(tmp_path)
    settings = Settings.from_file(config)
    client = DestinationMailbox()
    _put(client, 'INBOX', 1, mail('m'))
    _put(client, 'INBOX', 2, mail('m'))
    client.logout = lambda: None
    calls = []
    monkeypatch.setattr(cli_handlers, 'migration_lock', lambda _settings: nullcontext())
    monkeypatch.setattr(cli_handlers, 'build_authenticator', lambda *args, **kwargs: object())
    def fake_connect(mailbox, auth, *, purpose):
        calls.append((mailbox.email, purpose))
        return client
    monkeypatch.setattr(cli_handlers, 'connect', fake_connect)
    arguments = SimpleNamespace(quarantine_duplicates=False)
    assert cli_handlers.run_destination_deduplication(settings, arguments, tmp_path / 'reports') == 0
    assert calls == [('new@example.org', 'DESTINATION deduplication')]
    assert len(list((tmp_path / 'reports').glob('*.csv'))) == 1
