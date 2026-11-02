"""Source credential persistence must be opt-in, encrypted, and account-scoped."""
from __future__ import annotations

import json
from imaplib import IMAP4
from unittest.mock import MagicMock
from pathlib import Path

import pytest

from mail_migrator import auth, cli, credentials, imap
from mail_migrator.config import MailboxSettings
from mail_migrator.exceptions import AuthenticationError


class FakePasswordStore:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str, int], str] = {}
        self.writes = 0

    @staticmethod
    def key(settings: MailboxSettings) -> tuple[str, str, int]:
        return settings.email.casefold(), settings.host.casefold(), settings.port

    def get(self, settings: MailboxSettings) -> str | None:
        return self.data.get(self.key(settings))

    def set(self, settings: MailboxSettings, password: str) -> None:
        self.data[self.key(settings)] = password
        self.writes += 1

    def delete(self, settings: MailboxSettings) -> bool:
        return self.data.pop(self.key(settings), None) is not None


class FakeClient:
    def __init__(self, *, accepted: str) -> None:
        self.accepted = accepted
        self.attempts: list[tuple[str, str]] = []

    def login(self, username: str, password: str) -> None:
        self.attempts.append((username, password))
        if password != self.accepted:
            raise IMAP4.error("[AUTHENTICATIONFAILED] Authentication failed")


def mailbox(email: str = "mum@ntlworld.com", host: str = "imap.virginmedia.com") -> MailboxSettings:
    return MailboxSettings(email=email, provider="standard", host=host, port=993, auth="password")


def test_password_saved_only_after_successful_source_login(monkeypatch):
    store = FakePasswordStore()
    monkeypatch.setattr(auth, "getpass", lambda *_: "new-app-password")
    monkeypatch.setattr(auth, "_stdin_is_interactive", lambda: True)
    account = mailbox()
    client = FakeClient(accepted="new-app-password")
    authenticator = auth.build_authenticator(account, use_saved_password=True, save_password=True, password_store=store)
    assert store.get(account) is None
    authenticator.authenticate(client)
    assert store.get(account) == "new-app-password"
    assert store.writes == 1
    authenticator.authenticate(client)
    assert store.writes == 1


def test_invalid_password_not_saved(monkeypatch):
    store = FakePasswordStore()
    monkeypatch.setattr(auth, "getpass", lambda *_: "incorrect")
    monkeypatch.setattr(auth, "_stdin_is_interactive", lambda: True)
    account = mailbox()
    authenticator = auth.build_authenticator(account, use_saved_password=True, save_password=True, password_store=store)
    with pytest.raises(IMAP4.error, match="Authentication failed"):
        authenticator.authenticate(FakeClient(accepted="correct"))
    assert store.get(account) is None


def test_saved_password_reused_without_prompt(monkeypatch):
    store = FakePasswordStore()
    account = mailbox()
    store.set(account, "saved-password")
    monkeypatch.setattr(auth, "getpass", lambda *_: pytest.fail("must not prompt"))
    authenticator = auth.build_authenticator(account, use_saved_password=True, password_store=store)
    authenticator.authenticate(FakeClient(accepted="saved-password"))
    assert store.writes == 1


def test_stale_cached_password_is_cleared_on_explicit_auth_rejection(monkeypatch):
    store = FakePasswordStore()
    account = mailbox()
    store.set(account, "stale")
    monkeypatch.setattr(auth, "getpass", lambda *_: pytest.fail("prompt belongs to connect"))
    authenticator = auth.build_authenticator(account, use_saved_password=True, save_password=True,
                                             password_store=store)
    with pytest.raises(auth.SavedPasswordRejected, match="rejected and cleared"):
        authenticator.authenticate(FakeClient(accepted="new"))
    assert store.get(account) is None


def test_rejected_cached_credential_recovers_on_fresh_connection(monkeypatch):
    store = FakePasswordStore()
    account = mailbox()
    store.set(account, "stale")
    authenticator = auth.build_authenticator(account, use_saved_password=True, save_password=True,
                                             password_store=store)
    prompts = []

    def prompt(message):
        prompts.append(message)
        return "correct-new-password"

    monkeypatch.setattr(auth, "getpass", prompt)
    clients = []

    class LoginClient(FakeClient):
        def __init__(self, *args, **kwargs):
            super().__init__(accepted="correct-new-password")
            self.closed = False
        def logout(self):
            self.closed = True

    def new_client(*args, **kwargs):
        client = LoginClient()
        clients.append(client)
        return client

    monkeypatch.setattr(imap, "IMAPClient", new_client)
    connected = imap.connect(account, authenticator, purpose="SOURCE")
    assert connected is clients[1]
    assert clients[0].closed
    assert not clients[1].closed
    assert clients[0].attempts == [(account.email, "stale")]
    assert clients[1].attempts == [(account.email, "correct-new-password")]
    assert len(prompts) == 1
    assert store.get(account) == "correct-new-password"
    assert store.writes == 2


def test_transient_or_noncredential_server_errors_do_not_clear_cached_password(monkeypatch):
    store = FakePasswordStore()
    account = mailbox()
    store.set(account, "cached")
    authenticator = auth.build_authenticator(account, use_saved_password=True, save_password=True,
                                             password_store=store)
    monkeypatch.setattr(auth, "getpass", lambda *_: pytest.fail("must not prompt"))

    class ServerUnavailable:
        def login(self, *_):
            raise IMAP4.error("User is authenticated but not connected")
        def logout(self):
            pass

    monkeypatch.setattr(imap, "IMAPClient", lambda *_a, **_kw: ServerUnavailable())
    with pytest.raises(AuthenticationError, match="authenticated but not connected"):
        imap.connect(account, authenticator, purpose="SOURCE")
    assert store.get(account) == "cached"


def test_network_errors_do_not_clear_cached_password(monkeypatch):
    store = FakePasswordStore()
    account = mailbox()
    store.set(account, "cached")
    authenticator = auth.build_authenticator(account, use_saved_password=True, save_password=True,
                                             password_store=store)
    monkeypatch.setattr(auth, "getpass", lambda *_: pytest.fail("must not prompt"))

    class Disconnected:
        def login(self, *_):
            raise ConnectionResetError("IMAP socket reset")
        def logout(self):
            pass

    monkeypatch.setattr(imap, "IMAPClient", lambda *_a, **_kw: Disconnected())
    with pytest.raises(AuthenticationError, match="IMAP socket reset"):
        imap.connect(account, authenticator, purpose="SOURCE")
    assert store.get(account) == "cached"


def test_recovery_bad_new_password_is_not_saved(monkeypatch):
    store = FakePasswordStore()
    account = mailbox()
    store.set(account, "stale")
    authenticator = auth.build_authenticator(account, use_saved_password=True, save_password=True,
                                             password_store=store)
    monkeypatch.setattr(auth, "getpass", lambda *_: "incorrect-replacement")

    class BadLoginClient:
        def login(self, *_):
            raise IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")
        def logout(self):
            pass

    monkeypatch.setattr(imap, "IMAPClient", lambda *_a, **_kw: BadLoginClient())
    with pytest.raises(AuthenticationError, match="IMAP authentication failed"):
        imap.connect(account, authenticator, purpose="SOURCE")
    assert store.get(account) is None


def test_hidden_flags_not_in_help():
    help_text = cli.make_parser().format_help()
    assert "--check-connections" not in help_text
    assert cli.make_parser().parse_args(["--check-connections"]).check_connections is True


def test_ordinary_migration_enables_automatic_source_password_save(monkeypatch, tmp_path):
    from mail_migrator import cli_handlers
    
    cfg = make_config(tmp_path)
    captured = []

    def fake_build_authenticator(settings, **kwargs):
        captured.append((settings, kwargs))
        return MagicMock()

    class Session:
        def logout(self):
            pass

    class Ledger:
        def __init__(self, *args, **kwargs):
            pass
        def bind_scope(self, *_):
            pass
        def transfer_states(self, *_):
            return {}
        def close(self):
            pass

    monkeypatch.setattr(cli, "build_authenticator", fake_build_authenticator)
    monkeypatch.setattr(cli, "connect", lambda *args, **kwargs: Session())
    monkeypatch.setattr(cli, "ReconnectingSession", lambda *args, **kwargs: Session())
    monkeypatch.setattr(cli, "CopyLedger", Ledger)
    monkeypatch.setattr(cli_handlers, "supports_multiappend", lambda *args, **kwargs: False)
    monkeypatch.setattr(cli_handlers, "ParallelUploader", lambda *args, **kwargs: MagicMock())
    monkeypatch.setattr(cli_handlers, "migrate", lambda *args, **kwargs: (0, 0))
    monkeypatch.setattr(cli, "run_preflight", lambda *args, **kwargs: type("Preflight", (), {
        "selectable_folder_count": 0, "destination_folder_count": 0,
        "free_disk_bytes": 1_000_000_000, "warnings": (),
    })())
    monkeypatch.setattr(cli_handlers, "reconcile_uncertain_uploads", lambda *args, **kwargs: type(
        "Reconciled", (), {"unresolved": 0})())
    assert cli.main(["--config", str(cfg), "--limit", "1"]) == 0
    assert captured[0][1]["use_saved_password"] is True
    assert captured[0][1]["save_password"] is True
    assert captured[1][1] == {'use_saved_password': True, 'save_password': True}


def test_update_forces_prompt_and_only_replaces_after_valid_login(monkeypatch):
    store = FakePasswordStore()
    account = mailbox()
    store.set(account, "old")
    monkeypatch.setattr(auth, "getpass", lambda *_: "new")
    monkeypatch.setattr(auth, "_stdin_is_interactive", lambda: True)
    authenticator = auth.build_authenticator(account, use_saved_password=True, save_password=True,
                                             update_password=True, password_store=store)
    assert store.get(account) == "old"
    with pytest.raises(IMAP4.error, match="Authentication failed"):
        authenticator.authenticate(FakeClient(accepted="old"))
    assert store.get(account) == "old"
    authenticator.authenticate(FakeClient(accepted="new"))
    assert store.get(account) == "new"


def test_different_accounts_and_hosts_have_distinct_credentials():
    store = FakePasswordStore()
    original = mailbox()
    second = mailbox(email="dad@ntlworld.com")
    moved_provider = mailbox(host="imap.junara.com")
    store.set(original, "mum-key")
    store.set(second, "dad-key")
    store.set(moved_provider, "junara-key")
    assert [store.get(item) for item in (original, second, moved_provider)] == [
        "mum-key", "dad-key", "junara-key",
    ]
    assert store.delete(second) is True
    assert store.get(original) == "mum-key"
    assert store.get(second) is None
    assert store.delete(second) is False


def test_no_explicit_save_means_password_not_persisted(monkeypatch):
    store = FakePasswordStore()
    monkeypatch.setattr(auth, "getpass", lambda *_: "temporary")
    monkeypatch.setattr(auth, "_stdin_is_interactive", lambda: True)
    account = mailbox()
    authenticator = auth.build_authenticator(account, use_saved_password=True, password_store=store)
    authenticator.authenticate(FakeClient(accepted="temporary"))
    assert store.get(account) is None


def test_windows_vault_key_includes_endpoint_and_normalises_case():
    first = mailbox("Test@NTLWORLD.com", "IMAP.VIRGINMEDIA.COM")
    second = mailbox("test@ntlworld.com", "imap.virginmedia.com")
    other = mailbox("test@ntlworld.com", "imap.junara.com")
    assert credentials.SystemCredentialStore._identity(first) == credentials.SystemCredentialStore._identity(second)
    assert credentials.SystemCredentialStore._identity(first) != credentials.SystemCredentialStore._identity(other)


def test_plaintext_storage_is_never_a_fallback(monkeypatch):
    monkeypatch.setattr(credentials, "SystemCredentialStore", lambda: (_ for _ in ()).throw(AuthenticationError("unsafe backend")))
    assert credentials.system_password_store(required=False) is None
    with pytest.raises(AuthenticationError, match="Secure source-password storage unavailable"):
        credentials.system_password_store(required=True)


def test_outlook_oauth_ignores_app_password_vault(monkeypatch):
    account = MailboxSettings(email="new@outlook.com", provider="outlook", host="outlook.office365.com",
                              port=993, auth="microsoft_oauth", client_id="test-client")
    sentinel = object()
    monkeypatch.setattr(auth, "MicrosoftAuthenticator", lambda settings: sentinel)
    monkeypatch.setattr(auth, "system_password_store", lambda **_: pytest.fail("no vault for OAuth"))
    assert auth.build_authenticator(account, use_saved_password=True) is sentinel


def make_config(tmp_path: Path, *, source_auth: str = "password") -> Path:
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({
        "source": {"email": "mum@ntlworld.com", "provider": "standard", "host": "imap.virginmedia.com",
                   "auth": source_auth, **({"client_id": "test"} if source_auth == "microsoft_oauth" else {})},
        "destination": {"email": "new@example.net", "provider": "standard", "host": "imap.example.net"},
    }))
    return cfg


def test_forget_flag_deletes_and_exits_without_connecting(monkeypatch, tmp_path, capsys):
    cfg = make_config(tmp_path)
    store = FakePasswordStore()
    account = mailbox()
    store.set(account, "saved")
    monkeypatch.setattr(cli, "system_password_store", lambda **_: store)
    monkeypatch.setattr(cli, "connect", lambda *args, **kwargs: pytest.fail("forget must not connect"))
    assert cli.main(["--config", str(cfg), "--forget-source-password"]) == 0
    assert store.get(account) is None
    assert "Removed saved source password" in capsys.readouterr().out


def test_source_password_flags_are_exclusive(tmp_path):
    cfg = make_config(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--config", str(cfg), "--forget-source-password", "--update-source-password"])
    assert exc.value.code == 2


def test_forget_rejects_migration_arguments(tmp_path):
    cfg = make_config(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--config", str(cfg), "--forget-source-password", "--limit", "10"])
    assert exc.value.code == 2
