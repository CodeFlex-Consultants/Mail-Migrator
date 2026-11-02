"""Duplicate report data structures and persistence."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, UTC
from hashlib import sha256
from pathlib import Path
import json
from typing import NamedTuple

from ..utils import write_private_text, write_private_csv
from ..constants import REPORT_NAME_MAX_LENGTH, REPORT_HASH_SUFFIX_LENGTH

__all__ = [
    "DuplicateGroup",
    "DuplicateReport",
    "VerificationKey",
    "save_duplicate_report",
    "flat_quarantine_folder",
    "is_quarantine_folder",
    "QUARANTINE_ROOT",
    "QUARANTINE_FLAT_PREFIX",
]


class VerificationKey(NamedTuple):
    target_folder: str
    message_id: str
    sender: str
    date: str
    subject: str
    mime_digest: str

    @classmethod
    def from_identity(cls, target: str, signature: tuple[str, str, str, str], digest_hex: str) -> VerificationKey:
        return cls(target, signature[0], signature[1], signature[2], signature[3], digest_hex)

QUARANTINE_ROOT = "Mail Migrator Duplicates"
QUARANTINE_FLAT_PREFIX = "Mail Migrator Duplicates - "


@dataclass(slots=True)
class DuplicateGroup:
    """A group of duplicate messages within a folder."""
    folder: str
    uidvalidity: int | None
    keeper_uid: int
    duplicate_uids: list[int]
    message_id: str
    sender: str
    date: str
    subject: str
    mime_digest: str
    flags: list[str]
    eligible: bool
    reason: str = ""
    quarantined_uids: list[int] = field(default_factory=list)
    verified_uids: list[int] = field(default_factory=list)
    match_method: str = "message-id-and-content"
    member_signatures: dict[int, tuple[str, str, str, str]] = field(default_factory=dict)


@dataclass(slots=True)
class DuplicateReport:
    """Complete duplicate scan report."""
    destination: str
    destination_host: str
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    folders_scanned: int = 0
    messages_scanned: int = 0
    unindexable_messages: int = 0
    skipped_folders: list[str] = field(default_factory=list)
    groups: list[DuplicateGroup] = field(default_factory=list)
    review_groups: list[DuplicateGroup] = field(default_factory=list)

    @property
    def candidates(self) -> int:
        return sum(len(group.duplicate_uids) for group in self.groups)

    @property
    def review_candidates(self) -> int:
        return sum(len(group.duplicate_uids) for group in self.review_groups)

    @property
    def eligible_candidates(self) -> int:
        return sum(len(group.duplicate_uids) for group in self.groups if group.eligible)

    @property
    def quarantined(self) -> int:
        return sum(len(group.quarantined_uids) for group in self.groups)

    @property
    def verified_quarantined(self) -> int:
        return sum(len(group.verified_uids) for group in self.groups)


def flat_quarantine_folder(source_folder: str, delimiter: str) -> str:
    """Top-level mailbox, not a slash-separated IMAP-only child hierarchy.

    Outlook.com can advertise IMAP paths that New Outlook does not render as
    children. Keep names readable for normal folders; hash nested paths to
    avoid collisions with literal names containing the separator replacement.
    """
    nested = delimiter in source_folder
    name = source_folder.replace(delimiter, " - ").replace("/", " - ").replace("\\", " - ")
    name = " ".join(name.split())[:REPORT_NAME_MAX_LENGTH]
    if not name:
        raise ValueError("Quarantine source folder cannot be empty")
    suffix = f" [{sha256(source_folder.encode('utf-8')).hexdigest()[:REPORT_HASH_SUFFIX_LENGTH]}]" if nested else ""
    return f"{QUARANTINE_FLAT_PREFIX}{name}{suffix}"


def is_quarantine_folder(name: str, delimiter: str) -> bool:
    """Check if a folder name is a quarantine folder."""
    folded = name.casefold()
    return (folded == QUARANTINE_ROOT.casefold()
            or folded.startswith((QUARANTINE_ROOT + delimiter).casefold())
            or folded.startswith(QUARANTINE_FLAT_PREFIX.casefold()))


def save_duplicate_report(report: DuplicateReport, directory: Path, *, stem: str | None = None) -> tuple[Path, Path]:
    """Detailed local review artefacts; atomic replacement on subsequent updates."""
    directory.mkdir(parents=True, exist_ok=True)
    stem = stem or f"destination-dedupe-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}"
    json_path, csv_path = directory / f"{stem}.json", directory / f"{stem}.csv"
    payload = {
        "destination": report.destination, "destination_host": report.destination_host,
        "created_at": report.created_at, "folders_scanned": report.folders_scanned,
        "messages_scanned": report.messages_scanned,
        "unindexable_messages": report.unindexable_messages, "candidates": report.candidates,
        "eligible_candidates": report.eligible_candidates, "quarantined": report.quarantined,
        "verified_quarantined": report.verified_quarantined,
        "skipped_folders": report.skipped_folders,
        "review_candidates": report.review_candidates,
        "groups": [asdict(group) for group in report.groups],
        "review_groups": [asdict(group) for group in report.review_groups],
    }
    json_tmp = json_path.with_suffix(".json.tmp")
    if json_tmp.exists():
        json_tmp.unlink()
    write_private_text(json_tmp, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    json_tmp.replace(json_path)
    csv_tmp = csv_path.with_suffix(".csv.tmp")
    if csv_tmp.exists():
        csv_tmp.unlink()
    csv_rows: list[tuple] = [
        ("folder", "keep_uid", "duplicate_uid", "status", "eligible", "reason", "sender", "subject", "date", "message_id", "match_method")
    ]
    for group in (*report.groups, *report.review_groups):
        for uid in group.duplicate_uids:
            csv_rows.append((group.folder, group.keeper_uid, uid,
                             "verified" if uid in group.verified_uids else
                             "quarantined" if uid in group.quarantined_uids else
                             "pending",
                             "yes" if group.eligible else "no",
                             group.reason, group.sender, group.subject, group.date, group.message_id, group.match_method))
    write_private_csv(csv_tmp, csv_rows)
    csv_tmp.replace(csv_path)
    return json_path, csv_path
