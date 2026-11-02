"""Tests for RFC 10022 UIDBATCHES support."""
from __future__ import annotations

import pytest
from tests.fakes import Mailbox, mail
from mail_migrator.imap_extensions import uidbatches, _parse_uidbatches_response
from mail_migrator.folders import supports_uidbatches
from mail_migrator.identity import _partition_uids_by_ranges


class _UIDBatchesMailbox(Mailbox):
    """Mailbox fake with UIDBATCHES support."""

    def __init__(self, *, messages: dict[int, bytes], uidbatches_ranges: list[tuple[int, int]] | None = None):
        super().__init__(
            is_source=False,
            folders=[((b"\\Inbox",), b"/", "INBOX")],
        )
        for uid, data in sorted(messages.items()):
            self.messages["INBOX"][uid] = _Item(data)
        self.uidbatches_supported = uidbatches_ranges is not None
        self.uidbatches_ranges = uidbatches_ranges or []

    def select_folder(self, name: str, readonly: bool = True):
        self.selected = name
        msgs = self.messages.get(name, {})
        max_uid = max(msgs, default=0)
        return {
            b"UIDVALIDITY": 1,
            b"UIDNEXT": max_uid + 1,
            b"EXISTS": len(msgs),
        }


class _Item:
    def __init__(self, data: bytes):
        self.data = data
        self.gmail_id = None


def _make_messages(count: int, *, start_uid: int = 1) -> dict[int, bytes]:
    return {uid: mail(str(uid)) for uid in range(start_uid, start_uid + count)}


def test_supports_uidbatches_detects_capability():
    mb = _UIDBatchesMailbox(messages=_make_messages(5), uidbatches_ranges=[(5, 1)])
    assert supports_uidbatches(mb) is True


def test_supports_uidbatches_returns_false_when_not_advertised():
    mb = _UIDBatchesMailbox(messages=_make_messages(5))
    assert supports_uidbatches(mb) is False


def test_parse_uidbatches_response_single_range():
    data = [b'* UIDBATCHES (TAG "A001") 215295:99696']
    result = _parse_uidbatches_response(data)
    assert result == [(215295, 99696)]


def test_parse_uidbatches_response_multiple_ranges():
    data = [b'* UIDBATCHES (TAG "A001") 215295:99696,99695:20351,20350:1']
    result = _parse_uidbatches_response(data)
    assert result == [(215295, 99696), (99695, 20351), (20350, 1)]


def test_parse_uidbatches_response_empty():
    data = [b'* UIDBATCHES (TAG "A001") ']
    result = _parse_uidbatches_response(data)
    assert result == []


def test_parse_uidbatches_response_no_match():
    data = [b'* OK Some other response']
    result = _parse_uidbatches_response(data)
    assert result == []


def test_uidbatches_validates_minimum_batch_size():
    mb = _UIDBatchesMailbox(messages=_make_messages(5), uidbatches_ranges=[(5, 1)])
    with pytest.raises(ValueError, match="batch_size must be >= 500"):
        uidbatches(mb, batch_size=100)


def test_uidbatches_validates_batch_range_format():
    mb = _UIDBatchesMailbox(messages=_make_messages(5), uidbatches_ranges=[(5, 1)])
    with pytest.raises(ValueError, match="Invalid batch_range format"):
        uidbatches(mb, batch_size=500, batch_range="1:10; DROP TABLE users")


def test_partition_uids_by_ranges_basic():
    uids = [1, 2, 3, 10, 11, 20, 21, 22]
    ranges = [(22, 10), (9, 1)]
    batches = _partition_uids_by_ranges(uids, ranges)
    assert len(batches) == 2
    assert sorted(batches[0]) == [10, 11, 20, 21, 22]
    assert sorted(batches[1]) == [1, 2, 3]


def test_partition_uids_by_ranges_with_remainder():
    uids = [1, 5, 10, 15, 20]
    ranges = [(20, 10)]
    batches = _partition_uids_by_ranges(uids, ranges)
    assert len(batches) == 2
    assert sorted(batches[0]) == [10, 15, 20]
    assert sorted(batches[1]) == [1, 5]


def test_partition_uids_by_ranges_empty_uids():
    uids = []
    ranges = [(10, 1)]
    batches = _partition_uids_by_ranges(uids, ranges)
    assert batches == []


def test_partition_uids_by_ranges_empty_ranges():
    uids = [1, 2, 3]
    ranges = []
    batches = _partition_uids_by_ranges(uids, ranges)
    assert len(batches) == 1
    assert sorted(batches[0]) == [1, 2, 3]


def test_existing_mailbox_index_uses_uidbatches_when_supported(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 10)
    msgs = _make_messages(15)
    ranges = [(15, 8), (7, 1)]
    mb = _UIDBatchesMailbox(messages=msgs, uidbatches_ranges=ranges)

    from mail_migrator.identity import ExistingMailboxIndex
    index = ExistingMailboxIndex(mb, "INBOX")

    assert index._supports_uidbatches is True
    assert len(index.by_signature) > 0


def test_existing_mailbox_index_falls_back_when_not_supported(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 10)
    msgs = _make_messages(15)
    mb = _UIDBatchesMailbox(messages=msgs)

    from mail_migrator.identity import ExistingMailboxIndex
    index = ExistingMailboxIndex(mb, "INBOX")

    assert index._supports_uidbatches is False
    assert len(index.by_signature) > 0


def test_existing_mailbox_index_handles_uidbatches_failure(monkeypatch):
    monkeypatch.setattr("mail_migrator.identity.INITIAL_INDEX_WINDOW", 10)
    msgs = _make_messages(15)
    mb = _UIDBatchesMailbox(messages=msgs, uidbatches_ranges=[])
    mb.uidbatches_supported = True

    class _FailingConn:
        def command(self, cmd):
            return (b"NO", [b"[TOOFEW] Minimum batch size is 500"])
    mb._conn = _FailingConn()

    from mail_migrator.identity import ExistingMailboxIndex
    index = ExistingMailboxIndex(mb, "INBOX")

    assert index._supports_uidbatches is False
    assert len(index.by_signature) > 0
