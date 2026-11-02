"""Portable IMAP folder discovery, special-use mapping and safe creation."""
from __future__ import annotations
from typing import Any
from collections.abc import Iterable
import time
from imapclient import IMAPClient
from .exceptions import FolderCreationError, FolderMappingError, ImapOperationError, is_recoverable_imap_error
from .types import Provider
from .constants import (
    IMAP_FLAG_NOSELECT, IMAP_FLAG_TRASH, IMAP_FLAG_JUNK, IMAP_FLAG_ALL,
    IMAP_FLAG_INBOX, IMAP_FLAG_SENT, IMAP_FLAG_ARCHIVE, IMAP_FLAG_IMPORTANT,
    IMAP_FLAG_DRAFTS,
    IMAP_SEARCH_ALL, IMAP_CAPABILITY_MOVE, IMAP_CAPABILITY_UIDBATCHES,
    FOLDER_RETRY_DELAYS,
    GMAIL_VIRTUAL_FOLDER_PATHS, GMAIL_ALL_MAIL_PATHS, GMAIL_NAMESPACE_PREFIXES,
)

PRESERVED_FLAGS = {b"\\seen", b"\\answered", b"\\flagged", b"\\draft"}

def normalise_flag(flag: bytes | str) -> bytes:
    if isinstance(flag, bytes):
        return flag.lower()
    return flag.encode("ascii", errors="ignore").lower()

def transferable_flags(raw_flags: Iterable[bytes | str]) -> tuple[bytes, ...]:
    """Exclude \\Deleted so destination retention rules never purge imported messages."""
    return tuple(
        flag for flag in map(normalise_flag, raw_flags)
        if flag in PRESERVED_FLAGS
    )

def gmail_transferable_flags(raw_flags: Iterable[bytes | str]) -> tuple[bytes, ...]:
    """Exclude \\Draft so source drafts are imported as archived content, not live drafts."""
    return tuple(
        flag for flag in transferable_flags(raw_flags)
        if flag != b"\\draft"
    )

def normalise_delimiter(delimiter: bytes | str | None) -> str:
    """IMAPClient returns LIST hierarchy delimiters as bytes, folder names as str."""
    if delimiter is None or delimiter == b"" or delimiter == "":
        return "/"
    return delimiter.decode("ascii") if isinstance(delimiter, bytes) else delimiter

def is_noselect_folder(flags: Iterable[bytes | str]) -> bool:
    """Check if folder flags indicate it cannot be selected."""
    return any(normalise_flag(flag).lower() == IMAP_FLAG_NOSELECT for flag in flags)

def extract_delimiter(folders: list[tuple[Any, Any, str]]) -> str:
    """Extract the hierarchy delimiter from a folder list, defaulting to '/'."""
    return normalise_delimiter(next((sep for _flags, sep, _name in folders if sep), "/"))

def read_uidvalidity(metadata: dict[bytes, Any], folder_name: str) -> int:
    """Extract UIDVALIDITY from folder metadata, raising if missing."""
    from .exceptions import UidValidityError
    validity = int(metadata.get(b"UIDVALIDITY", 0))
    if not validity:
        raise UidValidityError(f"Missing UIDVALIDITY for folder {folder_name!r}")
    return validity

def verify_uidvalidity(metadata: dict[bytes, Any], folder_name: str, expected: int) -> None:
    """Verify UIDVALIDITY matches expected value, raising if changed or missing."""
    from .exceptions import UidValidityError
    validity = read_uidvalidity(metadata, folder_name)
    if validity != expected:
        raise UidValidityError(f"UIDVALIDITY changed in {folder_name!r}; expected {expected}, got {validity}")

SOURCE_TRASH_NAMES = {"trash", "deleted items", "deleted messages", "deleted", "bin", "recycle bin"}

SOURCE_FOLDER_ROLES = {
    "inbox": "inbox",
    "sent": "sent", "sent items": "sent", "sent mail": "sent", "sent messages": "sent",
    "drafts": "drafts", "draft": "drafts",
    "archive": "archive", "archives": "archive",
    "trash": "deleted", "deleted": "deleted", "deleted items": "deleted",
    "junk": "junk", "junk email": "junk", "spam": "junk",
}
SPECIAL_FLAG_ROLES = {
    IMAP_FLAG_INBOX: "inbox", IMAP_FLAG_SENT: "sent", IMAP_FLAG_DRAFTS: "drafts",
    IMAP_FLAG_ARCHIVE: "archive", IMAP_FLAG_ALL: "archive", IMAP_FLAG_TRASH: "deleted", IMAP_FLAG_JUNK: "junk",
}
NATIVE_FALLBACK_FOLDERS = {
    "inbox": ("INBOX", "Inbox"),
    "sent": ("Sent Items", "Sent", "Sent Mail"),
    "drafts": ("Drafts",),
    "archive": ("Archive",),
}
PRESERVED_FOLDERS = {"deleted": "Imported Deleted Items", "junk": "Imported Junk Email"}



def detect_folder_role(folder_name: str, flags: Iterable[bytes | str]) -> str | None:
    for flag in flags:
        role = SPECIAL_FLAG_ROLES.get(normalise_flag(flag).lower())
        if role:
            return role
    return SOURCE_FOLDER_ROLES.get(folder_name.casefold())

def source_is_virtual_gmail_folder(name: str, flags: Iterable[bytes | str]) -> bool:
    """Gmail Starred/Important are views, not independent message folders."""
    special = {normalise_flag(flag).lower() for flag in flags}
    return bool(special.intersection({IMAP_FLAG_IMPORTANT, b"\\flagged"})) or name.casefold() in {
        *GMAIL_VIRTUAL_FOLDER_PATHS,
    }


def source_is_gmail_all_mail(name: str, flags: Iterable[bytes | str]) -> bool:
    return IMAP_FLAG_ALL in {normalise_flag(flag).lower() for flag in flags} or name.casefold() in {
        *GMAIL_ALL_MAIL_PATHS,
    }


def native_folder_for_source(
    source_folder: str,
    source_delimiter: bytes | str | None,
    source_flags: Iterable[bytes | str],
    target_folders: list[tuple[Any, Any, str]],
    target_delimiter: str,
    *,
    target_provider: str | Provider = "outlook",
) -> str:
    """Resolve provider special-use flags before fallback folder names.

    Provider system folders may be nested, e.g. [Gmail]/Sent Mail.
    Imported junk and trash always use ordinary retention-safe labels.
    """
    parts = source_folder.split(normalise_delimiter(source_delimiter))
    source_flag_set = {normalise_flag(flag).lower() for flag in source_flags}
    role = next((SPECIAL_FLAG_ROLES[f] for f in source_flag_set if f in SPECIAL_FLAG_ROLES), None)
    if role is None:
        # Gmail system folders have a reserved parent. Do not copy that parent.
        if len(parts) == 2 and parts[0].casefold() in GMAIL_NAMESPACE_PREFIXES:
            role = SOURCE_FOLDER_ROLES.get(parts[1].casefold())
            if parts[1].casefold() == "all mail":
                role = "archive"
        else:
            role = SOURCE_FOLDER_ROLES.get(parts[0].casefold())
    if role in PRESERVED_FOLDERS:
        root = PRESERVED_FOLDERS[role]
    elif role:
        from_flags = next(
            (name for flags, _separator, name in target_folders
             if any(SPECIAL_FLAG_ROLES.get(normalise_flag(flag).lower()) == role for flag in flags)),
            None,
        )
        available = {name.casefold(): name for _flags, _separator, name in target_folders}
        root = from_flags or next(
            (available[label.casefold()] for label in NATIVE_FALLBACK_FOLDERS.get(role, ())
             if label.casefold() in available), None
        )
        if root is None:
            if role == "archive" and target_provider == Provider.GMAIL:
                raise FolderMappingError("Gmail All Mail folder not advertised; cannot safely import archived messages")
            raise FolderMappingError(f"Cannot identify the destination's actual {role} folder")
    else:
        available = {name.casefold(): name for _flags, _separator, name in target_folders}
        root = available.get(parts[0].casefold(), parts[0])

    # A special Gmail parent path is not a user label. The special folder is the leaf.
    suffix = [] if len(parts) == 2 and parts[0].casefold() in GMAIL_NAMESPACE_PREFIXES and role is not None else parts[1:]
    if target_provider == Provider.GMAIL and suffix and role and role not in PRESERVED_FOLDERS:
        # Gmail's system labels cannot reliably contain children. Preserve hierarchy in regular labels.
        return target_delimiter.join([f"Imported {parts[0]}", *suffix])
    return target_delimiter.join([root, *suffix])

def is_source_trash_folder(source_folder: str, flags: Iterable[bytes | str]) -> bool:
    if any(normalise_flag(flag).lower() == IMAP_FLAG_TRASH for flag in flags):
        return True
    return source_folder.casefold() in SOURCE_TRASH_NAMES

def advertises_capability(client: IMAPClient, capability: str) -> bool:
    """Check if the IMAP server advertises a specific capability."""
    return any(
        (cap.decode("ascii") if isinstance(cap, bytes) else cap).upper() == capability.upper()
        for cap in client.capabilities()
    )


def supports_move(client: IMAPClient) -> bool:
    return advertises_capability(client, IMAP_CAPABILITY_MOVE)


def supports_uidbatches(client: IMAPClient) -> bool:
    """Check if the IMAP server advertises RFC 10022 UIDBATCHES support."""
    return advertises_capability(client, IMAP_CAPABILITY_UIDBATCHES)



def is_recoverable_folder_error(error: Exception) -> bool:
    """Check if a folder operation error is recoverable via retry."""
    return is_recoverable_imap_error(error)

def recover_target_session(client: IMAPClient, *, operation: str) -> None:
    """Re-authenticate only for read-only folder operations, never after APPEND."""
    reconnect = getattr(client, "reconnect", None)
    if callable(reconnect):
        print(f"  Reconnecting destination IMAP to recover {operation}...", flush=True)
        reconnect()


def _handle_folder_retry(client: IMAPClient, attempt: int, error: Exception, operation_name: str) -> None:
    """Shared backoff + reconnect logic for folder operation retries.

    Raises the appropriate error when retries are exhausted or the error is not recoverable.
    Returns silently when the caller should retry.
    """
    if not is_recoverable_folder_error(error):
        raise ImapOperationError(
            f"Destination could not {operation_name} folder: {error}"
        ) from error
    if attempt == len(FOLDER_RETRY_DELAYS):
        raise ImapOperationError(
            f"Destination could not {operation_name} folder after "
            f"{attempt + 1} attempts: {error}"
        ) from error
    delay = FOLDER_RETRY_DELAYS[attempt]
    print(
        f"  Destination folder not ready ({error}); "
        f"retrying {operation_name} in {delay:g}s",
        flush=True,
    )
    time.sleep(delay)
    if attempt >= 1:
        try:
            recover_target_session(client, operation=f"{operation_name}")
        except Exception as reconnect_error:
            print(f"  Destination reconnect unsuccessful: {reconnect_error}", flush=True)


def ensure_folder(client: IMAPClient, folder: str, delimiter: str, known: set[str]) -> None:
    """Create missing folders, handling ambiguous CREATE acknowledgements safely.

    If CREATE raises after the server has created the folder, verify by LIST
    before sending another CREATE. No message-upload command is retried here.
    """
    parts = folder.split(delimiter)
    for index in range(1, len(parts) + 1):
        current = delimiter.join(parts[:index])
        if current.casefold() in known:
            continue

        for attempt in range(len(FOLDER_RETRY_DELAYS) + 1):
            try:
                client.create_folder(current)
                known.add(current.casefold())
                print(f"  Created Destination folder: {current}", flush=True)
                break
            except Exception as error:
                description = str(error).casefold()
                already_exists = "already exists" in description or "alreadyexist" in description
                
                if already_exists or is_recoverable_folder_error(error):
                    # CREATE may have taken effect even though its response was lost.
                    # A successful LIST confirmation is authoritative; don't re-CREATE.
                    try:
                        names = {name.casefold() for _flags, _sep, name in client.list_folders()}
                        known.update(names)
                        if current.casefold() in names:
                            print(f"  Verified Destination folder already exists: {current}", flush=True)
                            break
                    except Exception:
                        pass

                try:
                    _handle_folder_retry(client, attempt, error, f"CREATE {current!r}")
                except ImapOperationError as retry_error:
                    raise FolderCreationError(str(retry_error)) from retry_error

def select_outlook_folder(client: IMAPClient, folder: str) -> None:
    """Wait for newly created Destination folders to become selectable.

    SELECT is read-only and safe to retry. Do not apply these retries to APPEND:
    an upload may have succeeded before its acknowledgement was lost.
    """
    for attempt in range(len(FOLDER_RETRY_DELAYS) + 1):
        try:
            client.select_folder(folder, readonly=True)
            return
        except Exception as error:
            _handle_folder_retry(client, attempt, error, f"SELECT {folder!r}")


def open_source_folder(client: Any, folder: str) -> tuple[int, list[int]]:
    """Select a source folder read-only and return (uidvalidity, uids).
    
    Consolidates the common pattern of selecting a folder, reading UIDVALIDITY,
    and searching for all UIDs. Used across engine, audit, backup, source_cleanup,
    and gmail_destination modules.
    """
    selected = client.select_folder(folder, readonly=True)
    validity = read_uidvalidity(selected, folder)
    uids = list(client.search([IMAP_SEARCH_ALL]))
    return validity, uids


def iter_migratable_folders(
    source_client: IMAPClient,
    target_folders: list[tuple[Any, Any, str]],
    target_delimiter: str,
    policy: Any,
    *,
    target_provider: str | Provider,
    gmail_all_mail: bool,
    trash_folder: str | None = None,
) -> Iterable[tuple[str, str, tuple]]:
    """Iterate over source folders that should be migrated, yielding (source, destination, info).
    
    Encapsulates the common pattern of filtering noselect folders, applying provider
    skip rules, and resolving destination folder names. For Gmail destinations, uses
    label-based resolution; for others, uses native folder mapping.
    
    Args:
        source_client: Source IMAP client
        target_folders: List of target folder tuples (flags, delimiter, name)
        target_delimiter: Target folder hierarchy delimiter
        policy: Source provider policy
        target_provider: Target provider (gmail, outlook, etc.)
        gmail_all_mail: Whether to include Gmail All Mail folder
        trash_folder: Optional trash folder name to skip (for source cleanup)
    
    Yields:
        Tuples of (source_folder, destination_folder, folder_info)
    """
    for flags, source_delimiter, source_folder in policy.ordered_folders(source_client.list_folders()):
        if is_noselect_folder(flags):
            continue
        if trash_folder is not None and source_folder.casefold() == trash_folder.casefold():
            continue
        folder_info = (flags, source_delimiter, source_folder)
        if policy.should_skip(folder_info, include_all_mail=gmail_all_mail):
            continue
        
        if target_provider == Provider.GMAIL:
            from .gmail_destination import resolve_gmail_destination_folder
            destination = resolve_gmail_destination_folder(
                source_folder, flags, source_delimiter, target_folders, target_delimiter,
            )
        else:
            destination = native_folder_for_source(
                source_folder, source_delimiter, flags, target_folders, target_delimiter,
                target_provider=target_provider,
            )
        
        yield source_folder, destination, folder_info
