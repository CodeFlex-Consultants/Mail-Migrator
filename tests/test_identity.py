"""Tests for ExistingMailboxIndex lazy/incremental indexing."""
from __future__ import annotations

from tests.fakes import Mailbox, mail


class _LazyMailbox(Mailbox):
    """Mailbox fake that returns EXISTS/UIDNEXT from select_folder."""

    def __init__(self, *, messages: dict[int, bytes], uidvalidity: int = 1):
        super().__init__(
            is_source=False,
            folders=[((b"\\Inbox",), b"/", "INBOX")],
        )
        self._uidvalidity = uidvalidity
        for uid, data in sorted(messages.items()):
            self.messages["INBOX"][uid] = _Item(data)
        self.search_calls: list[list[str]] = []

    def select_folder(self, name: str, readonly: bool = True):
        self.selected = name
        msgs = self.messages.get(name, {})
        max_uid = max(msgs, default=0)
        return {
            b"UIDVALIDITY": self._uidvalidity,
            b"UIDNEXT": max_uid + 1,
            b"EXISTS": len(msgs),
        }

    def search(self, criteria: list[str]):
        self.search_calls.append(list(criteria))
        return super().search(criteria)


class _Item:
    def __init__(self, data: bytes):
        self.data = data
        self.gmail_id = None


def _make_messages(count: int, *, start_uid: int = 1, start_id: int = 1) -> dict[int, bytes]:
    return {
        uid: mail(str(start_id + i))
        for i, uid in enumerate(range(start_uid, start_uid + count))
    }


def test_small_folder_loads_all_uids(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 10)
    msgs = _make_messages(5)
    mb = _LazyMailbox(messages=msgs)

    from mail_migrator.identity import ExistingMailboxIndex
    index = ExistingMailboxIndex(mb, "INBOX")

    assert not index._partial
    assert index.highest_uid == 5
    uid_searches = [c for c in mb.search_calls if c[0] == "UID"]
    assert len(uid_searches) == 0
    all_searches = [c for c in mb.search_calls if c == ["ALL"]]
    assert len(all_searches) == 1


def test_large_folder_loads_partial(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 5)
    msgs = _make_messages(12)
    mb = _LazyMailbox(messages=msgs)

    from mail_migrator.identity import ExistingMailboxIndex
    index = ExistingMailboxIndex(mb, "INBOX")

    assert index._partial
    uid_searches = [c for c in mb.search_calls if c[0] == "UID"]
    assert len(uid_searches) == 1
    assert "8:*" in uid_searches[0][1]
    all_searches = [c for c in mb.search_calls if c == ["ALL"]]
    assert len(all_searches) == 0


def test_ensure_full_index_on_contains_miss(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 5)
    msgs = _make_messages(12)
    mb = _LazyMailbox(messages=msgs)

    from mail_migrator.identity import ExistingMailboxIndex, message_signature, message_payload_digest
    index = ExistingMailboxIndex(mb, "INBOX")
    assert index._partial

    old_msg = msgs[1]
    sig = message_signature(old_msg)
    digest = message_payload_digest(old_msg)
    assert sig is not None

    index.contains(sig, digest)
    assert not index._partial

    index.matching_payloads([old_msg])
    found = index.contains(sig, digest)
    assert found

    older_searches = [c for c in mb.search_calls if c[0] == "UID" and c[1].startswith("1:")]
    assert len(older_searches) == 1


def test_ensure_full_index_on_find_remote_uid_miss(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 5)
    msgs = _make_messages(12)
    mb = _LazyMailbox(messages=msgs)

    from mail_migrator.identity import ExistingMailboxIndex, message_signature, message_payload_digest
    index = ExistingMailboxIndex(mb, "INBOX")
    assert index._partial

    old_msg = msgs[2]
    sig = message_signature(old_msg)
    digest = message_payload_digest(old_msg)
    assert sig is not None

    index.find_remote_uid(sig, digest)
    assert not index._partial

    index.matching_payloads([old_msg])
    uid = index.find_remote_uid(sig, digest)
    assert uid == 2


def test_ensure_full_index_on_has_signature_miss(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 5)
    msgs = _make_messages(12)
    mb = _LazyMailbox(messages=msgs)

    from mail_migrator.identity import ExistingMailboxIndex, message_signature
    index = ExistingMailboxIndex(mb, "INBOX")
    assert index._partial

    old_msg = msgs[1]
    sig = message_signature(old_msg)
    assert sig is not None

    assert index.has_signature(sig)
    assert not index._partial


def test_contains_remote_with_refetch_triggers_full_index(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 5)
    msgs = _make_messages(12)
    mb = _LazyMailbox(messages=msgs)

    from mail_migrator.identity import ExistingMailboxIndex, message_signature, message_payload_digest
    index = ExistingMailboxIndex(mb, "INBOX")
    assert index._partial

    old_msg = msgs[1]
    sig = message_signature(old_msg)
    digest = message_payload_digest(old_msg)
    assert sig is not None

    index.contains_remote_with_refetch(sig, digest)
    assert not index._partial

    index.matching_payloads([old_msg])
    found = index.contains_remote_with_refetch(sig, digest)
    assert found


def test_partial_index_finds_recent_messages_immediately(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 5)
    msgs = _make_messages(12)
    mb = _LazyMailbox(messages=msgs)

    from mail_migrator.identity import ExistingMailboxIndex, message_signature, message_payload_digest
    index = ExistingMailboxIndex(mb, "INBOX")
    assert index._partial

    recent_msg = msgs[12]
    sig = message_signature(recent_msg)
    assert sig is not None

    assert index.has_signature(sig)
    assert index._partial

    index.matching_payloads([recent_msg])
    digest = message_payload_digest(recent_msg)
    assert index.contains(sig, digest)
    assert index._partial


def test_ensure_full_index_is_idempotent(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 5)
    msgs = _make_messages(12)
    mb = _LazyMailbox(messages=msgs)

    from mail_migrator.identity import ExistingMailboxIndex
    index = ExistingMailboxIndex(mb, "INBOX")

    index._ensure_full_index()
    assert not index._partial

    older_searches_before = len([c for c in mb.search_calls if c[0] == "UID" and c[1].startswith("1:")])

    index._ensure_full_index()

    older_searches_after = len([c for c in mb.search_calls if c[0] == "UID" and c[1].startswith("1:")])
    assert older_searches_after == older_searches_before


def test_empty_folder_not_partial(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 5)
    mb = _LazyMailbox(messages={})

    from mail_migrator.identity import ExistingMailboxIndex
    index = ExistingMailboxIndex(mb, "INBOX")

    assert not index._partial
    assert index.highest_uid == 0


def test_persist_and_reload_from_cache(tmp_path, monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 100)
    msgs = _make_messages(5)
    mb = _LazyMailbox(messages=msgs, uidvalidity=42)

    from mail_migrator.identity import ExistingMailboxIndex
    from mail_migrator.index_store import IndexStore
    from mail_migrator.types import IndexContext

    store = IndexStore(tmp_path / "index_cache.db")
    index_context = IndexContext(
        store=store,
        destination_host="imap.test",
        destination_email="new@test.com",
    )
    index = ExistingMailboxIndex(
        mb, "INBOX",
        index_context=index_context,
    )
    assert index.highest_uid == 5
    index.persist()

    mb2 = _LazyMailbox(messages=msgs, uidvalidity=42)
    index2 = ExistingMailboxIndex(
        mb2, "INBOX",
        index_context=index_context,
    )
    assert index2.highest_uid == 5
    assert len(index2.by_signature) > 0
    all_searches = [c for c in mb2.search_calls if c == ["ALL"]]
    assert len(all_searches) == 0
    store.close()


def test_cache_invalidated_on_uidvalidity_change(tmp_path, monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 100)
    msgs = _make_messages(5)

    from mail_migrator.identity import ExistingMailboxIndex
    from mail_migrator.index_store import IndexStore
    from mail_migrator.types import IndexContext

    store = IndexStore(tmp_path / "index_cache.db")
    mb1 = _LazyMailbox(messages=msgs, uidvalidity=42)
    index_context = IndexContext(
        store=store,
        destination_host="imap.test",
        destination_email="new@test.com",
    )
    index1 = ExistingMailboxIndex(
        mb1, "INBOX",
        index_context=index_context,
    )
    index1.persist()

    mb2 = _LazyMailbox(messages=msgs, uidvalidity=99)
    ExistingMailboxIndex(
        mb2, "INBOX",
        index_context=index_context,
    )
    all_searches = [c for c in mb2.search_calls if c == ["ALL"]]
    assert len(all_searches) == 1
    store.close()


def test_incremental_fetch_after_cache_reload(tmp_path, monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 100)
    msgs_initial = _make_messages(5)

    from mail_migrator.identity import ExistingMailboxIndex
    from mail_migrator.index_store import IndexStore
    from mail_migrator.types import IndexContext

    store = IndexStore(tmp_path / "index_cache.db")
    mb1 = _LazyMailbox(messages=msgs_initial, uidvalidity=42)
    index_context = IndexContext(
        store=store,
        destination_host="imap.test",
        destination_email="new@test.com",
    )
    index1 = ExistingMailboxIndex(
        mb1, "INBOX",
        index_context=index_context,
    )
    index1.persist()

    msgs_extended = dict(msgs_initial)
    msgs_extended.update(_make_messages(3, start_uid=6, start_id=6))
    mb2 = _LazyMailbox(messages=msgs_extended, uidvalidity=42)
    index2 = ExistingMailboxIndex(
        mb2, "INBOX",
        index_context=index_context,
    )
    assert index2.highest_uid == 8
    uid_searches = [c for c in mb2.search_calls if c[0] == "UID"]
    assert len(uid_searches) == 2
    assert uid_searches[0] == ["UID", "1:5"]
    assert uid_searches[1] == ["UID", "6:*"]
    store.close()
