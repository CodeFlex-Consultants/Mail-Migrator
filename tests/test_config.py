from __future__ import annotations
import json
from pathlib import Path

import pytest

from mail_migrator.config import Settings
from mail_migrator.ledger import CopyLedger
from mail_migrator.exceptions import ConfigurationError


def profile(tmp_path: Path, source: dict, destination: dict, **opts) -> Settings:
    path = tmp_path / "family.json"
    path.write_text(json.dumps({"source": source, "destination": destination, **opts}))
    return Settings.from_file(path)


def test_standard_to_gmail_without_microsoft_app(tmp_path):
    config = profile(tmp_path,
        {"provider": "standard", "email": "old@example.org", "host": "mail.example.org"},
        {"provider": "gmail", "email": "new@gmail.com"})
    assert config.source.auth == "password"
    assert config.destination.host == "imap.gmail.com"
    assert config.destination.auth == "password"


def test_gmail_to_standard_destination(tmp_path):
    config = profile(tmp_path,
        {"provider": "gmail", "email": "old@gmail.com"},
        {"provider": "standard", "email": "new@example.org", "host": "imap.example.org"})
    assert config.source.host == "imap.gmail.com"
    assert config.destination.provider == "standard"


def test_shared_microsoft_app_with_new_profiles(tmp_path):
    app = tmp_path / "microsoft_app.json"
    app.write_text('{"client_id":"shared-id"}')
    path = tmp_path / "mum.json"
    path.write_text(json.dumps({"source":{"provider":"gmail","email":"mum@gmail.com"},
                                "destination":{"provider":"outlook","email":"mum@outlook.com"}}))
    config = Settings.from_file(path, shared_app_path=app)
    assert config.destination.client_id == "shared-id"


def test_missing_microsoft_app_fails_but_gmail_does_not(tmp_path):
    with pytest.raises(ConfigurationError, match="client_id"):
        profile(tmp_path, {"provider":"gmail","email":"a@gmail.com"},
                {"provider":"outlook","email":"b@outlook.com"})


def test_source_destination_identical_rejected(tmp_path):
    with pytest.raises(ConfigurationError, match="same mailbox"):
        profile(tmp_path, {"provider":"gmail","email":"a@gmail.com"},
                {"provider":"gmail","email":"a@gmail.com"})


def test_ledger_format_preserves_columns(tmp_path):
    from sqlite3 import connect
    settings = profile(tmp_path, {"provider":"standard","email":"old@example.org","host":"imap.old"},
                       {"provider":"standard","email":"new@example.org","host":"imap.new"})
    ledger = CopyLedger(tmp_path / "migration.sqlite")
    ledger.record(settings, "INBOX", 321, 12, "INBOX")
    assert ledger.copied_uids(settings, "INBOX", 321, "INBOX") == {12}
    ledger.close()
    from contextlib import closing
    with closing(connect(tmp_path / "migration.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM copied").fetchone()[0] == 1


def test_gmail_copy_and_identity_are_one_transaction(tmp_path):
    import sqlite3

    config = profile(tmp_path,
        {"provider": "gmail", "email": "old@gmail.com"},
        {"provider": "standard", "email": "new@example.org", "host": "imap.new"},
    )
    ledger = CopyLedger(tmp_path / "journal.sqlite")
    try:
        ledger.db.execute("""CREATE TRIGGER reject_gmail_identity
            BEFORE INSERT ON gmail_message_seen
            BEGIN SELECT RAISE(FAIL, 'simulated disk error'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            ledger.record(config, "INBOX", 321, 123, "INBOX", gmail_id=777)
        assert ledger.copied_uids(config, "INBOX", 321, "INBOX") == set()
        assert ledger.known_gmail_ids(config) == set()
    finally:
        ledger.close()


def test_misspelled_configuration_option_rejected(tmp_path):
    path = tmp_path / "test.json"
    path.write_text(json.dumps({
        "source": {"email": "old@gmail.com", "provider": "gmail"},
        "destination": {"email": "new@gmail.com", "provider": "gmail"},
        "paralell_uploads": 10,
    }))
    with pytest.raises(ConfigurationError, match="paralell_uploads"):
        Settings.from_file(path)


def test_outlook_basic_password_configuration_rejected(tmp_path):
    path = tmp_path / "test.json"
    path.write_text(json.dumps({
        "source": {"email": "old@gmail.com", "provider": "gmail"},
        "destination": {"email": "new@outlook.com", "provider": "outlook", "auth": "password"},
    }))
    with pytest.raises(ConfigurationError, match="OAuth2"):
        Settings.from_file(path)
