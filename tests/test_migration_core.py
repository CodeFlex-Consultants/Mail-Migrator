from __future__ import annotations

from dataclasses import replace

import pytest

from fakes import Item, Mailbox, mail, make_settings, make_source_mailbox, make_target_mailbox
from mail_migrator.audit import audit_mailboxes
from mail_migrator.engine import migrate
from mail_migrator.gmail_destination import migrate_to_gmail
from mail_migrator.ledger import CopyLedger
from mail_migrator.locking import migration_lock
from mail_migrator.types import TransferState
from mail_migrator.reporting import MigrationReport
from mail_migrator.exceptions import DestinationBindingError, LockError


def configuration(*, source_provider='standard', dest_provider='outlook'):
    if dest_provider == 'outlook':
        return make_settings(
            source_provider=source_provider,
            source_host='imap.source.test',
            dest_provider='outlook',
            dest_host='imap.target.test',
            dest_auth='microsoft_oauth',
            client_id='demo',
            batch_size=2,
        )
    return make_settings(
        source_provider=source_provider,
        source_host='imap.source.test',
        dest_provider=dest_provider,
        dest_host='imap.target.test',
        batch_size=2,
    )


def source(*names):
    return make_source_mailbox(list(names))


def target():
    return make_target_mailbox([
        ((b'\\Inbox',), b'/', 'INBOX'),
        ((b'\\Archive',), b'/', 'Archive'),
    ])


def test_destination_host_mismatch_fails_closed(tmp_path):
    cfg = configuration()
    with CopyLedger(tmp_path / 'journal.db') as ledger:
        ledger.bind_scope(cfg)
        ledger.record(cfg, 'INBOX', 10, 1, 'INBOX')
    different = replace(cfg, destination=replace(cfg.destination, host='imap.different.test'))
    with CopyLedger(tmp_path / 'journal.db') as ledger:
        with pytest.raises(DestinationBindingError, match='different destination'):
            ledger.bind_scope(different)


def test_second_process_lock_is_rejected(tmp_path):
    cfg = configuration()
    with migration_lock(cfg, directory=tmp_path):
        with pytest.raises(LockError, match='already running'):
            with migration_lock(cfg, directory=tmp_path):
                pass
    with migration_lock(cfg, directory=tmp_path):
        pass


def test_audit_detects_missing_copy_and_repair_is_explicit(tmp_path):
    cfg = configuration()
    src = source('INBOX')
    src.messages['INBOX'][1] = Item(mail('repair'))
    dst = target()
    with CopyLedger(tmp_path / 'journal.db') as ledger:
        assert migrate(cfg, ledger, src, dst)[0] == 1
        dst.messages['INBOX'].clear()  # Simulate user deleting imported copy.
        before = audit_mailboxes(cfg, ledger, src, dst)
        assert before.missing == 1 and not before.complete
        assert ledger.copied_uids(cfg, 'INBOX', 321, 'INBOX') == {1}
        plan = audit_mailboxes(cfg, ledger, src, dst, repair=True)
        assert plan.missing == 1
        assert ledger.copied_uids(cfg, 'INBOX', 321, 'INBOX') == set()
        assert migrate(cfg, ledger, src, dst)[0] == 1
        after = audit_mailboxes(cfg, ledger, src, dst)
        assert after.complete and after.verified == 1


def test_audit_reconciles_forwarded_message_without_creating_copy(tmp_path):
    cfg = configuration()
    src = source('INBOX')
    raw = mail('forwarded')
    src.messages['INBOX'][1] = Item(raw)
    dst = target()
    dst.messages['INBOX'][12] = Item(b'Received: mx-relay\r\n' + raw)
    with CopyLedger(tmp_path / 'journal.db') as ledger:
        result = audit_mailboxes(cfg, ledger, src, dst)
        assert result.verified == 1 and result.complete
        assert migrate(cfg, ledger, src, dst)[0] == 0


def test_message_without_id_can_be_verified_by_exact_raw_bytes(tmp_path):
    cfg = configuration()
    src = source('INBOX')
    raw = b'From: test@example.org\r\nSubject: No message ID\r\n\r\nBody\r\n'
    src.messages['INBOX'][1] = Item(raw)
    dst = target()
    with CopyLedger(tmp_path / 'journal.db') as ledger:
        assert migrate(cfg, ledger, src, dst)[0] == 1
        audit = audit_mailboxes(cfg, ledger, src, dst)
        assert audit.verified == 1 and audit.unverifiable == 0


class GmailTarget(Mailbox):
    def __init__(self):
        super().__init__(is_source=False, folders=[
            ((b'\\Inbox',), b'/', 'INBOX'),
            ((b'\\All',), b'/', '[Gmail]/All Mail'),
            ((b'\\Sent',), b'/', '[Gmail]/Sent Mail'),
        ])
        self.labels: dict[int, set[str]] = {}

    def append(self, folder, message, flags=(), msg_time=None):
        assert folder == '[Gmail]/All Mail'
        super().append(folder, message, flags=flags, msg_time=msg_time)
        last = max(self.messages[folder])
        self.messages[folder][last] = Item(message, gmail_id=1000 + last)

    def search(self, criteria):
        if criteria[0] == 'X-GM-MSGID':
            return [uid for uid, item in self.messages[self.selected].items()
                    if str(item.gmail_id) == str(criteria[1])]
        return super().search(criteria)

    def fetch(self, uids, fields):
        if fields == ['X-GM-MSGID']:
            return {uid: {b'X-GM-MSGID': self.messages[self.selected][uid].gmail_id} for uid in uids}
        return super().fetch(uids, fields)

    def add_gmail_labels(self, uids, labels):
        assert self.selected == '[Gmail]/All Mail'
        for uid in uids:
            self.labels.setdefault(uid, set()).update(labels)
            for label in labels:
                if label in self.messages:
                    self.messages[label][max(self.messages[label], default=0) + 1] = self.messages[self.selected][uid]


def test_gmail_destination_preserves_two_labels_on_one_physical_message(tmp_path):
    cfg = configuration(dest_provider='gmail')
    raw = mail('same-in-two-folders')
    src = source('Friends', 'Work')
    src.messages['Friends'][1] = Item(raw)
    src.messages['Work'][2] = Item(raw)
    dst = GmailTarget()
    with CopyLedger(tmp_path / 'journal.db') as ledger:
        assert migrate_to_gmail(cfg, ledger, src, dst)[0] == 1
        assert len(dst.messages['[Gmail]/All Mail']) == 1
        assert dst.labels[1] == {'Friends', 'Work'}
        assert migrate_to_gmail(cfg, ledger, src, dst)[0] == 0
        assert len(dst.appended) == 1


def test_gmail_destination_recovers_label_store_failure_without_new_append(tmp_path):
    cfg = configuration(dest_provider='gmail')
    src = source('Friends')
    src.messages['Friends'][1] = Item(mail('label-uncertain'))
    dst = GmailTarget()
    real_add = dst.add_gmail_labels
    attempts = 0

    def fail_once(uids, labels):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError('Lost STORE response')
        real_add(uids, labels)

    dst.add_gmail_labels = fail_once
    with CopyLedger(tmp_path / 'journal.db') as ledger:
        with pytest.raises(ConnectionError):
            migrate_to_gmail(cfg, ledger, src, dst)
        assert len(dst.appended) == 1
        assert migrate_to_gmail(cfg, ledger, src, dst)[0] == 0
        assert dst.labels[1] == {'Friends'}


def test_ledger_transfer_state_and_report(tmp_path):
    cfg = configuration()
    with CopyLedger(tmp_path / 'journal.db') as ledger:
        ledger.record_upload_state(cfg, 'INBOX', 321, 7, 'INBOX', TransferState.UPLOADING)
        assert ledger.transfer_states(cfg)['uploading'] == 1
        ledger.record_upload_state(cfg, 'INBOX', 321, 7, 'INBOX', TransferState.VERIFIED,
                                   digest='abc', target_uid=44)
        assert ledger.transfer_states(cfg) == {'verified': 1}
    report = MigrationReport(source='source@example.org', destination='target@example.org')
    report.folders = {'INBOX': {'scanned': 1, 'verified': 1, 'missing': 0, 'unverifiable': 0}}
    report.finish('completed')
    json_path, csv_path = report.save(tmp_path / 'reports')
    assert '"status": "completed"' in json_path.read_text()
    assert 'INBOX,1,1,0,0' in csv_path.read_text()
