from __future__ import annotations
from dataclasses import dataclass
from typing import Any

from mail_migrator.config import MailboxSettings, Settings


def make_settings(
    *,
    source_email: str = "old@example.org",
    source_provider: str = "standard",
    source_host: str = "imap.example.org",
    source_auth: str = "password",
    dest_email: str = "new@example.org",
    dest_provider: str = "standard",
    dest_host: str = "imap.dest.test",
    dest_auth: str = "password",
    batch_size: int = 25,
    **dest_kwargs: Any,
) -> Settings:
    """Create a basic Settings object for tests with sensible defaults."""
    return Settings(
        source=MailboxSettings(
            email=source_email,
            provider=source_provider,
            host=source_host,
            port=993,
            auth=source_auth,
        ),
        destination=MailboxSettings(
            email=dest_email,
            provider=dest_provider,
            host=dest_host,
            port=993,
            auth=dest_auth,
            **dest_kwargs,
        ),
        batch_size=batch_size,
    )


def make_source_mailbox(folders: list[str] | None = None) -> Mailbox:
    """Create a source mailbox with the given folder names."""
    if folders is None:
        folders = ["INBOX"]
    return Mailbox(
        is_source=True,
        folders=[((), b"/", name) for name in folders],
    )


def make_target_mailbox(folders: list[tuple[tuple[bytes, ...], bytes, str]] | None = None) -> Mailbox:
    """Create a target mailbox with the given folder specifications."""
    if folders is None:
        folders = [((b"\\Inbox",), b"/", "INBOX")]
    return Mailbox(is_source=False, folders=folders)


def mail(identifier: str, body: str = "Mail content") -> bytes:
    return (
        f"Message-ID: <{identifier}@example.test>\r\n"
        f"From: Mailer <mailer@example.test>\r\n"
        "Date: Thu, 22 Oct 2026 08:00:00 +0000\r\n"
        f"Subject: Message {identifier}\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "\r\n"
        f"{body}\r\n"
    ).encode()


@dataclass(frozen=True)
class Item:
    data: bytes
    gmail_id: int | None = None


class Mailbox:
    """IMAP fake with per-folder UIDs and optional Gmail X-GM-MSGID values."""

    def __init__(self, *, is_source: bool, folders: list[tuple[tuple[bytes, ...], bytes, str]]):
        self.is_source = is_source
        self.folders = list(folders)
        self.messages: dict[str, dict[int, Item]] = {name: {} for _, _, name in folders}
        self.selected: str | None = None
        self.source_readonly: list[bool] = []
        self.appended: list[tuple[str, bytes]] = []
        self.moves: list[Any] = []
        self.fetch_calls: list[tuple[str, ...]] = []
        self.fail_after_append = False
        self.allow_move = False
        self.fail_move = False
        self.fail_after_move = False
        self.uidbatches_supported = False
        self.uidbatches_ranges: list[tuple[int, int]] = []
        self._conn = _FakeRawConnection(self)

    def list_folders(self):
        return list(self.folders)

    def create_folder(self, name: str):
        if name in self.messages:
            raise RuntimeError("already exists")
        self.folders.append(((), b"/", name))
        self.messages[name] = {}

    def select_folder(self, name: str, readonly: bool = True):
        self.selected = name
        if self.is_source:
            self.source_readonly.append(readonly)
        return {b"UIDVALIDITY": 321}

    def search(self, criteria: list[str]):
        assert self.selected is not None
        if criteria[0] == "UID":
            lower = int(str(criteria[1]).split(":")[0])
            return [uid for uid in self.messages[self.selected] if uid >= lower]
        return list(self.messages[self.selected])

    def fetch(self, uids: list[int], fields: list[str]):
        assert self.selected is not None
        self.fetch_calls.append(tuple(fields))
        results = {}
        for uid in uids:
            item = self.messages[self.selected][uid]
            if self.is_source:
                data = {b"RFC822": item.data, b"BODY[]": item.data,
                        b"INTERNALDATE": None, b"FLAGS": (b"\\Seen",)}
                if "X-GM-MSGID" in fields and item.gmail_id is not None:
                    data[b"X-GM-MSGID"] = item.gmail_id
                if "RFC822.SIZE" in fields:
                    data[b"RFC822.SIZE"] = len(item.data)
                results[uid] = data
            elif "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM DATE SUBJECT)]" in fields:
                results[uid] = {b"BODY[HEADER.FIELDS (MESSAGE-ID FROM DATE SUBJECT)]": item.data.split(b"\r\n\r\n")[0] + b"\r\n\r\n"}
            elif "BODY.PEEK[]" in fields:
                results[uid] = {b"BODY[]": item.data}
            elif "RFC822.SIZE" in fields:
                results[uid] = {b"RFC822.SIZE": len(item.data)}
            else:
                raise AssertionError("Unexpected target IMAP FETCH")
        return results

    def append(self, folder: str, message: bytes, flags=(), msg_time=None):
        self.appended.append((folder, message))
        items = self.messages[folder]
        items[max(items, default=0) + 1] = Item(message)
        if self.fail_after_append:
            self.fail_after_append = False
            raise ConnectionResetError("Server accepted append but disconnected")

    def capabilities(self):
        caps = [b"IMAP4rev1"]
        if self.allow_move:
            caps.append(b"MOVE")
        if self.uidbatches_supported:
            caps.append(b"UIDBATCHES")
        return tuple(caps)

    def move(self, uids: list[int], folder: str):
        if not self.allow_move:
            raise RuntimeError("MOVE not supported")
        if self.fail_move:
            raise ConnectionError("MOVE failed")
        if self.selected is None:
            raise AssertionError("No source folder selected")
        for uid in uids:
            item = self.messages[self.selected].pop(uid)
            items = self.messages[folder]
            items[max(items, default=0) + 1] = item
            self.moves.append((self.selected, uid, folder))
        if self.fail_after_move:
            self.fail_after_move = False
            raise ConnectionResetError("Server completed MOVE but response was lost")


class _FakeRawConnection:
    """Simulates the raw imaplib connection for UIDBATCHES commands."""

    def __init__(self, mailbox: Mailbox):
        self._mailbox = mailbox

    def command(self, cmd: str) -> tuple[bytes, list[bytes]]:
        if cmd.startswith("UIDBATCHES"):
            if not self._mailbox.uidbatches_supported:
                return (b"NO", [b"UIDBATCHES not supported"])
            ranges = self._mailbox.uidbatches_ranges
            if not ranges:
                return (b"OK", [b'* UIDBATCHES (TAG "A001") '])
            range_text = b",".join(f"{high}:{low}".encode() for high, low in ranges)
            return (b"OK", [b'* UIDBATCHES (TAG "A001") ' + range_text])
        return (b"NO", [b"Unknown command"])
