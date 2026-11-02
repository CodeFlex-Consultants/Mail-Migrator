from __future__ import annotations
from threading import get_ident
from unittest.mock import MagicMock, patch

import pytest

from mail_migrator.auth import PasswordAuthenticator
from mail_migrator.config import MailboxSettings
from mail_migrator.folders import ensure_folder, select_outlook_folder
from mail_migrator.imap import ParallelUploader, ReconnectingSession
from mail_migrator.providers import GMAIL, STANDARD
from mail_migrator.exceptions import ProviderError


def fake_mailbox():
    return MailboxSettings(email="target@example.org", provider="standard", host="imap.example.org", port=993, auth="password")


class Client:
    def __init__(self):
        self.calls = []
        self.closed = False

    def login(self, email, secret):
        self.calls.append(("login", email, secret))

    def append(self, folder, message, flags=(), msg_time=None):
        self.calls.append(("append", folder, message, get_ident()))

    def logout(self):
        self.closed = True


def test_password_authenticator_uses_imap_login_not_oauth():
    client = Client()
    PasswordAuthenticator("test@gmail.com", "app-password").authenticate(client)
    assert client.calls == [("login", "test@gmail.com", "app-password")]


def test_parallel_sessions_one_client_per_worker():
    clients = []

    def new_client(*args, **kwargs):
        client = Client()
        clients.append(client)
        return client

    with patch("mail_migrator.imap.IMAPClient", side_effect=new_client):
        uploader = ParallelUploader(fake_mailbox(), PasswordAuthenticator("test@gmail.com", "pw"), 10)
        try:
            futures = [uploader.submit("INBOX", b"message", (), None) for _ in range(25)]
            for future in futures:
                future.result()
            assert sum(len([v for v in c.calls if v[0] == "append"]) for c in clients) == 25
            assert len(clients) <= 10
            assert all(len({v[3] for v in c.calls if v[0] == "append"}) <= 1 for c in clients)
        finally:
            uploader.close()
    assert all(client.closed for client in clients)


def test_reconnect_establishes_new_session_before_dropping_old():
    old, fresh = Client(), Client()
    with patch("mail_migrator.imap.connect", return_value=fresh):
        session = ReconnectingSession(old, fake_mailbox(), PasswordAuthenticator("a", "b"))
        session.reconnect()
    assert old.closed is True
    assert fresh.closed is False
    session.logout()
    assert fresh.closed


def test_failed_reconnect_retains_previous_session():
    old = Client()
    with patch("mail_migrator.imap.connect", side_effect=ConnectionError("offline")):
        session = ReconnectingSession(old, fake_mailbox(), PasswordAuthenticator("a", "b"))
        with pytest.raises(ConnectionError):
            session.reconnect()
        assert not old.closed


def test_new_folder_select_eventually_consistent():
    client = MagicMock()
    client.select_folder.side_effect = [RuntimeError("User is authenticated but not connected"), None]
    with patch("mail_migrator.folders.time.sleep") as sleep:
        select_outlook_folder(client, "Projects")
    assert client.select_folder.call_count == 2
    assert sleep.call_count == 1


def test_ambiguous_folder_create_ack_verified_without_recreate():
    client = MagicMock()
    client.create_folder.side_effect = RuntimeError("User is authenticated but not connected")
    client.list_folders.return_value = [((), b"/", "Projects")]
    known = {"inbox"}
    ensure_folder(client, "Projects", "/", known)
    assert client.create_folder.call_count == 1
    assert "projects" in known


def test_gmail_policy_skips_only_virtual_important_and_starred():
    assert GMAIL.should_skip(((b"\\Flagged",), b"/", "[Gmail]/Starred"), include_all_mail=True)
    assert GMAIL.should_skip(((b"\\Important",), b"/", "[Gmail]/Important"), include_all_mail=True)
    assert not GMAIL.should_skip(((b"\\All",), b"/", "[Gmail]/All Mail"), include_all_mail=True)
    assert GMAIL.should_skip(((b"\\All",), b"/", "[Gmail]/All Mail"), include_all_mail=False)
    assert not STANDARD.should_skip(((b"\\Flagged",), b"/", "Starred"), include_all_mail=False)


def test_gmail_all_mail_ordered_last():
    folders = [((b"\\All",), b"/", "[Gmail]/All Mail"), ((), b"/", "INBOX")]
    assert GMAIL.ordered_folders(folders)[-1][2] == "[Gmail]/All Mail"


def test_gmail_requires_stable_message_id():
    with pytest.raises(ProviderError, match="X-GM-MSGID"):
        GMAIL.stable_message_id({b"RFC822": b"test"})
