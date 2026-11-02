"""Provider-specific IMAP behaviours behind a small policy contract."""
from __future__ import annotations

from typing import Any, Protocol
from collections.abc import Sequence

from .folders import source_is_gmail_all_mail, source_is_virtual_gmail_folder
from .exceptions import ProviderError
from .types import Provider
from .constants import GMAIL_EXT_MSGID, GMAIL_EXT_MSGID_BYTES

FolderInfo = tuple[Sequence[bytes | str], bytes | str | None, str]


class SourcePolicy(Protocol):
    """Source-specific folder semantics; the copy engine uses this interface."""

    @property
    def has_stable_cross_folder_id(self) -> bool: ...

    def ordered_folders(self, folders: list[FolderInfo]) -> list[FolderInfo]: ...

    def should_skip(self, folder: FolderInfo, *, include_all_mail: bool) -> bool: ...

    def is_aggregate_folder(self, folder: FolderInfo) -> bool: ...

    def extra_fetch_fields(self) -> list[str]: ...

    def stable_message_id(self, record: dict[bytes, Any]) -> int | None: ...


class StandardImapPolicy:
    has_stable_cross_folder_id = False

    def ordered_folders(self, folders: list[FolderInfo]) -> list[FolderInfo]:
        return folders

    def should_skip(self, folder: FolderInfo, *, include_all_mail: bool) -> bool:
        return False

    def is_aggregate_folder(self, folder: FolderInfo) -> bool:
        return False

    def extra_fetch_fields(self) -> list[str]:
        return []

    def stable_message_id(self, record: dict[bytes, Any]) -> int | None:
        return None


class GmailSourcePolicy(StandardImapPolicy):
    """Gmail labels share messages; All Mail is an aggregate, processed last."""

    has_stable_cross_folder_id = True

    def ordered_folders(self, folders: list[FolderInfo]) -> list[FolderInfo]:
        return sorted(folders, key=lambda f: (self.is_aggregate_folder(f), f[2].casefold()))

    def should_skip(self, folder: FolderInfo, *, include_all_mail: bool) -> bool:
        flags, _, name = folder
        return source_is_virtual_gmail_folder(name, flags) or (
            not include_all_mail and source_is_gmail_all_mail(name, flags)
        )

    def is_aggregate_folder(self, folder: FolderInfo) -> bool:
        flags, _, name = folder
        return source_is_gmail_all_mail(name, flags)

    def extra_fetch_fields(self) -> list[str]:
        return [GMAIL_EXT_MSGID]

    def stable_message_id(self, record: dict[bytes, Any]) -> int | None:
        raw_id = record.get(GMAIL_EXT_MSGID_BYTES)
        if raw_id is None:
            raise ProviderError(
                "Gmail did not return X-GM-MSGID; aborting to prevent label duplicates"
            )
        return int(raw_id)


STANDARD = StandardImapPolicy()
GMAIL = GmailSourcePolicy()


def source_policy(provider: str | Provider) -> SourcePolicy:
    return GMAIL if provider == Provider.GMAIL else STANDARD
