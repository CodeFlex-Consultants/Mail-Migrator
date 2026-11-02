"""Shared helpers for dedupe operations."""
from __future__ import annotations

from typing import Any

from ..folders import ensure_folder, normalise_flag
from ..identity import compute_message_identity
from ..constants import IMAP_SEARCH_ALL, IMAP_RESPONSE_FLAGS
from .report import VerificationKey

__all__ = [
    "ensure_folders_verified_batch",
    "verify_folders_visible",
    "verification_key_from_fields",
    "fetch_sorted_uids",
    "extract_flags",
]

_IGNORED_MESSAGE_FLAGS = {b"recent"}


def extract_flags(fields: dict[bytes, Any]) -> tuple[bytes, ...]:
    """Extract and normalize IMAP flags from FETCH response."""
    values = fields.get(IMAP_RESPONSE_FLAGS, ())
    if not isinstance(values, (tuple, list)):
        raise RuntimeError(f"Unexpected IMAP FLAGS response: {type(values).__name__}")
    return tuple(sorted({normalise_flag(flag).lower() for flag in values} - _IGNORED_MESSAGE_FLAGS))


def ensure_folders_verified_batch(
    client: Any,
    folder_names: list[str],
    delimiter: str,
    known: set[str],
    context: str = "Folder",
) -> list[str]:
    """Create multiple folders and verify they appear in IMAP LIST.
    
    Returns the list of folders that were newly created.
    Raises RuntimeError if any created folder was not returned by LIST.
    """
    created_folders: list[str] = []
    for folder_name in folder_names:
        if folder_name.casefold() not in known:
            ensure_folder(client, folder_name, delimiter, known)
            known.add(folder_name.casefold())
            created_folders.append(folder_name)
    verify_folders_visible(client, created_folders, context)
    return created_folders


def verify_folders_visible(client: Any, folder_names: list[str], context: str = "Folder") -> None:
    """Verify that all created folders appear in IMAP LIST.

    Raises RuntimeError if any folder was created but not returned by LIST.
    """
    if not folder_names:
        return
    re_advertised = client.list_folders()
    re_known = {name.casefold() for _f, _s, name in re_advertised}
    for folder_name in folder_names:
        if folder_name.casefold() not in re_known:
            raise RuntimeError(
                f"{context} {folder_name!r} was created but not returned by IMAP LIST. "
                "Cannot safely proceed with MOVE operations."
            )


def verification_key_from_fields(target: str, fields: dict) -> VerificationKey | None:
    """Compute message identity and create a VerificationKey.

    Returns None if identity computation fails.
    """
    signature, digest = compute_message_identity(fields)
    if signature is None:
        return None
    return VerificationKey.from_identity(target, signature, digest.hex())


def fetch_sorted_uids(client: Any) -> list[int]:
    """Fetch all UIDs from the selected folder and return them sorted."""
    return sorted(int(uid) for uid in client.search([IMAP_SEARCH_ALL]))
