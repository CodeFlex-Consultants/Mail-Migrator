"""Tests for IndexStore SQLite persistence."""
from __future__ import annotations

from mail_migrator.index_store import IndexStore


def test_round_trip_persist_and_load(tmp_path):
    store = IndexStore(tmp_path / "index_cache.db")
    sigs = {
        1: ("msg-id-1", "sender@test.com", "2026-01-01T00:00:00+00:00", "Subject 1"),
        5: ("msg-id-5", "sender@test.com", "2026-01-05T00:00:00+00:00", "Subject 5"),
    }
    store.save("imap.dest.test", "new@test.com", "INBOX", 42, 10, sigs)

    result = store.load("imap.dest.test", "new@test.com", "INBOX", 42)
    assert result is not None
    highest_uid, loaded_sigs = result
    assert highest_uid == 10
    assert loaded_sigs == sigs
    store.close()


def test_uidvalidity_change_invalidates_cache(tmp_path):
    store = IndexStore(tmp_path / "index_cache.db")
    sigs = {1: ("id", "from", "date", "subj")}
    store.save("host", "email", "INBOX", 100, 5, sigs)

    result = store.load("host", "email", "INBOX", 999)
    assert result is None
    store.close()


def test_missing_folder_returns_none(tmp_path):
    store = IndexStore(tmp_path / "index_cache.db")
    result = store.load("host", "email", "NONEXISTENT", 1)
    assert result is None
    store.close()


def test_save_replaces_existing(tmp_path):
    store = IndexStore(tmp_path / "index_cache.db")
    old_sigs = {1: ("old", "from", "date", "subj")}
    store.save("host", "email", "INBOX", 42, 5, old_sigs)

    new_sigs = {10: ("new", "from", "date", "subj")}
    store.save("host", "email", "INBOX", 42, 15, new_sigs)

    result = store.load("host", "email", "INBOX", 42)
    assert result is not None
    highest_uid, loaded_sigs = result
    assert highest_uid == 15
    assert loaded_sigs == new_sigs
    store.close()


def test_invalidate_removes_entry(tmp_path):
    store = IndexStore(tmp_path / "index_cache.db")
    sigs = {1: ("id", "from", "date", "subj")}
    store.save("host", "email", "INBOX", 42, 5, sigs)

    store.invalidate("host", "email", "INBOX")
    result = store.load("host", "email", "INBOX", 42)
    assert result is None
    store.close()


def test_context_manager(tmp_path):
    with IndexStore(tmp_path / "index_cache.db") as store:
        sigs = {1: ("id", "from", "date", "subj")}
        store.save("host", "email", "INBOX", 42, 5, sigs)

    with IndexStore(tmp_path / "index_cache.db") as store:
        result = store.load("host", "email", "INBOX", 42)
        assert result is not None


def test_multiple_folders_independent(tmp_path):
    store = IndexStore(tmp_path / "index_cache.db")
    inbox_sigs = {1: ("inbox-id", "from", "date", "subj")}
    sent_sigs = {2: ("sent-id", "from", "date", "subj")}
    store.save("host", "email", "INBOX", 42, 5, inbox_sigs)
    store.save("host", "email", "Sent", 42, 10, sent_sigs)

    inbox_result = store.load("host", "email", "INBOX", 42)
    sent_result = store.load("host", "email", "Sent", 42)
    assert inbox_result is not None
    assert sent_result is not None
    assert inbox_result[1] == inbox_sigs
    assert sent_result[1] == sent_sigs
    store.close()
