"""Independent, conservative destination-mailbox duplicate inventory and quarantine.

Only candidates within the same physical IMAP folder are considered. A match
requires a valid transport Message-ID, sender, date, subject, and decoded MIME
content (including attachments). Different flags or ambiguous message metadata
are never auto-quarantined. No permanent deletion is performed.
"""
from __future__ import annotations

from .report import (
    DuplicateGroup,
    DuplicateReport,
    VerificationKey,
    save_duplicate_report,
    flat_quarantine_folder,
    is_quarantine_folder,
    QUARANTINE_ROOT,
    QUARANTINE_FLAT_PREFIX,
)
from .scan import scan_destination
from .quarantine import quarantine_duplicates
from .inspect import inspect_quarantine

__all__ = [
    "DuplicateGroup",
    "DuplicateReport",
    "VerificationKey",
    "save_duplicate_report",
    "flat_quarantine_folder",
    "is_quarantine_folder",
    "QUARANTINE_ROOT",
    "QUARANTINE_FLAT_PREFIX",
    "scan_destination",
    "quarantine_duplicates",
    "inspect_quarantine",
]
