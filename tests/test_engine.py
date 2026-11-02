from __future__ import annotations

import pytest

from fakes import Item, Mailbox, mail
from mail_migrator.config import MailboxSettings, Settings
from mail_migrator.engine import migrate
from mail_migrator.folders import native_folder_for_source
from mail_migrator.identity import message_signature, message_payload_digest
from mail_migrator.ledger import CopyLedger
from mail_migrator.exceptions import ProviderError


def settings(source_provider="standard", target_provider="outlook", *, dedup=True):
    src = MailboxSettings(email="old@example.org", provider=source_provider, host="imap.example.org", port=993, auth="password")
    dst = MailboxSettings(email="new@outlook.com", provider=target_provider,
                          host="imap.destination.test", port=993,
                          auth="microsoft_oauth" if target_provider == "outlook" else "password",
                          client_id="test-client" if target_provider == "outlook" else None)
    return Settings(source=src, destination=dst, batch_size=2, deduplicate_existing=dedup)


def source(*folders):
    return Mailbox(is_source=True, folders=[(flags, b"/", folder) for flags, folder in folders])


def outlook():
    return Mailbox(is_source=False, folders=[
        ((b"\\Inbox",), b"/", "INBOX"),
        ((b"\\Sent",), b"/", "Sent Items"),
        ((b"\\Drafts",), b"/", "Drafts"),
        ((b"\\Archive",), b"/", "Archive"),
    ])


def gmail():
    return Mailbox(is_source=False, folders=[
        ((), b"/", "INBOX"),
        ((b"\\Noselect",), b"/", "[Gmail]"),
        ((b"\\All",), b"/", "[Gmail]/All Mail"),
        ((b"\\Sent",), b"/", "[Gmail]/Sent Mail"),
        ((b"\\Drafts",), b"/", "[Gmail]/Drafts"),
        ((b"\\Junk",), b"/", "[Gmail]/Spam"),
    ])


def test_gmail_target_maps_actual_special_folder_flags():
    boxes = gmail().list_folders()
    assert native_folder_for_source("Sent Items", b"/", (), boxes, "/", target_provider="gmail") == "[Gmail]/Sent Mail"
    assert native_folder_for_source("Archive", b"/", (), boxes, "/", target_provider="gmail") == "[Gmail]/All Mail"
    assert native_folder_for_source("INBOX", b"/", (), boxes, "/", target_provider="gmail") == "INBOX"
    assert native_folder_for_source("Spam", b"/", (), boxes, "/", target_provider="gmail") == "Imported Junk Email"
    assert native_folder_for_source("Sent Items/Old", b"/", (), boxes, "/", target_provider="gmail") == "Imported Sent Items/Old"


def test_gmail_source_system_folders_drop_google_prefix():
    boxes = outlook().list_folders()
    assert native_folder_for_source("[Gmail]/Sent Mail", b"/", (b"\\Sent",), boxes, "/") == "Sent Items"
    assert native_folder_for_source("[Gmail]/All Mail", b"/", (b"\\All",), boxes, "/") == "Archive"
    assert native_folder_for_source("[Gmail]/Spam", b"/", (b"\\Junk",), boxes, "/") == "Imported Junk Email"


def test_gmail_important_and_starred_virtual_views_skipped(tmp_path):
    cfg = settings("gmail")
    src = source(((), "INBOX"), ((b"\\Flagged",), "[Gmail]/Starred"),
                 ((b"\\Important",), "[Gmail]/Important"), ((b"\\All",), "[Gmail]/All Mail"))
    src.messages["INBOX"][1] = Item(mail("inbox"), gmail_id=100)
    src.messages["[Gmail]/Starred"][8] = Item(mail("star"), gmail_id=100)
    src.messages["[Gmail]/Important"][9] = Item(mail("important"), gmail_id=100)
    src.messages["[Gmail]/All Mail"][12] = Item(mail("inbox"), gmail_id=100)
    dst = outlook()
    with _ledger(tmp_path) as ledger:
        copied, _ = migrate(cfg, ledger, src, dst)
        assert copied == 1
        assert [folder for folder, _ in dst.appended] == ["INBOX"]
        assert ledger.copied_uids(cfg, "[Gmail]/All Mail", 321, "Archive") == {12}
        assert ledger.known_gmail_ids(cfg) == {100}
    assert all(src.source_readonly)


def test_gmail_only_archived_mail_is_preserved(tmp_path):
    cfg = settings("gmail")
    src = source(((), "INBOX"), ((b"\\All",), "[Gmail]/All Mail"))
    src.messages["[Gmail]/All Mail"][2] = Item(mail("archived"), gmail_id=800)
    dst = outlook()
    with _ledger(tmp_path) as ledger:
        assert migrate(cfg, ledger, src, dst)[0] == 1
        assert [folder for folder, _ in dst.appended] == ["Archive"]
        assert migrate(cfg, ledger, src, dst)[0] == 0


def test_two_gmail_labels_and_all_mail_do_not_create_third_archive_copy(tmp_path):
    cfg = settings("gmail")
    src = source(((), "INBOX"), ((), "Family"), ((b"\\All",), "[Gmail]/All Mail"))
    msg = mail("shared-label")
    for folder in src.messages:
        src.messages[folder][1] = Item(msg, gmail_id=90)
    dst = outlook()
    with _ledger(tmp_path) as ledger:
        assert migrate(cfg, ledger, src, dst)[0] == 2
        assert {folder for folder, _ in dst.appended} == {"Family", "INBOX"}
        assert "Archive" not in [folder for folder, _ in dst.appended]


def test_copy_only_and_native_folders(tmp_path):
    src = source(((), "INBOX"), ((), "Work"), ((), "Work/2026"))
    src.messages["INBOX"][1] = Item(mail("1"))
    src.messages["Work/2026"][3] = Item(mail("3"))
    dst = outlook()
    with _ledger(tmp_path) as ledger:
        assert migrate(settings(), ledger, src, dst)[0] == 2
        assert migrate(settings(), ledger, src, dst) == (0, 2)
        assert len(src.messages["INBOX"]) == 1
        assert all(src.source_readonly)
        assert "Work/2026" in dst.messages


def test_forwarded_message_is_not_duplicated(tmp_path):
    src = source(((), "INBOX"))
    msg = mail("forwarded")
    src.messages["INBOX"][5] = Item(msg)
    dst = outlook()
    dst.messages["INBOX"][2] = Item(b"Received: relay\r\n" + msg)
    with _ledger(tmp_path) as ledger:
        assert migrate(settings(), ledger, src, dst)[0] == 0
        assert ledger.copied_uids(settings(), "INBOX", 321, "INBOX") == {5}


def test_failure_after_append_is_deduped_on_next_run(tmp_path):
    src = source(((), "INBOX"))
    src.messages["INBOX"][3] = Item(mail("ambiguous"))
    dst = outlook()
    dst.fail_after_append = True
    with _ledger(tmp_path) as ledger:
        with pytest.raises(ConnectionResetError):
            migrate(settings(), ledger, src, dst)
        assert migrate(settings(), ledger, src, dst)[0] == 0
        assert len(dst.messages["INBOX"]) == 1


def test_missing_gmail_id_fails_closed(tmp_path):
    src = source(((), "INBOX"))
    src.messages["INBOX"][1] = Item(mail("missing-google-id"))
    dst = outlook()
    with _ledger(tmp_path) as ledger:
        with pytest.raises(ProviderError, match="X-GM-MSGID"):
            migrate(settings("gmail"), ledger, src, dst)
        assert not dst.appended


def test_idempotent_content_hash_ignores_forwarding_headers():
    raw = mail("repeat")
    assert message_signature(raw) == message_signature(b"Received: forwarded\r\n" + raw)
    assert message_payload_digest(raw) == message_payload_digest(b"Received: forwarded\r\n" + raw)


class _ledger:
    def __init__(self, path):
        self.path = path / "journal.sqlite"
    def __enter__(self):
        self.db = CopyLedger(self.path)
        return self.db
    def __exit__(self, *_):
        self.db.close()
