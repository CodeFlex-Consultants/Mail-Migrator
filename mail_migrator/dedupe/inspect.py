"""Inspect quarantine folders."""
from __future__ import annotations

from typing import Any

from ..folders import extract_delimiter
from ._helpers import fetch_sorted_uids
from .report import is_quarantine_folder

__all__ = ["inspect_quarantine"]


def inspect_quarantine(client: Any) -> bool:
    """Read-only inventory of existing quarantine folders and their content.
    
    Returns True if any quarantine folders were found, False otherwise.
    """
    advertised = client.list_folders()
    delimiter = extract_delimiter(advertised)
    quarantine_folders = [name for _f, _s, name in advertised if is_quarantine_folder(name, delimiter)]
    messages_scanned = 0
    for name in quarantine_folders:
        client.select_folder(name, readonly=True)
        uids = fetch_sorted_uids(client)
        messages_scanned += len(uids)

    return messages_scanned > 0
