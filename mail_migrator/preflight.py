"""Read-only mailbox discovery and migration prerequisites."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
from typing import Any

from .config import Settings
from .constants import MIN_FREE_DISK_BYTES
from .folders import native_folder_for_source, is_noselect_folder, extract_delimiter
from .providers import source_policy
from .types import Provider
from .exceptions import FolderMappingError


@dataclass(frozen=True, slots=True)
class PreflightResult:
    destination_folder_count: int
    selectable_folder_count: int
    free_disk_bytes: int
    warnings: tuple[str, ...]


def run_preflight(settings: Settings, source: Any, target: Any, state_directory: Path) -> PreflightResult:
    """Check all existing folder mappings without creating or modifying folders.

    Cannot prove destination write permission or remote quota: those require a
    real APPEND. Post-append verification remains mandatory in the engine.
    """
    source_folders = source.list_folders()
    destination_folders = target.list_folders()
    separator = extract_delimiter(destination_folders)
    selectable = 0
    warnings: list[str] = []
    policy = source_policy(settings.source.provider)
    if settings.destination.provider == Provider.GMAIL:
        from .gmail_destination import resolve_gmail_destination_folder
    for flags, source_separator, name in source_folders:
        if is_noselect_folder(flags):
            continue
        if policy.should_skip((flags, source_separator, name), include_all_mail=settings.gmail_all_mail):
            continue
        if settings.destination.provider == Provider.GMAIL:
            mapped = resolve_gmail_destination_folder(
                name, flags, source_separator, destination_folders, separator,
            )
        else:
            mapped = native_folder_for_source(
                name, source_separator, flags, destination_folders, separator,
                target_provider=settings.destination.provider,
            )
        if not mapped:
            raise FolderMappingError(f"No destination mapping for source folder {name!r}")
        selectable += 1
    if not selectable:
        warnings.append("Source mailbox exposes no selectable folders")
    if not settings.deduplicate_existing:
        warnings.append("Destination duplicate protection is disabled in this profile")
    existing_parent = state_directory
    while not existing_parent.exists() and existing_parent != existing_parent.parent:
        existing_parent = existing_parent.parent
    free = shutil.disk_usage(existing_parent).free
    if free < MIN_FREE_DISK_BYTES:
        warnings.append("Less than 1 GiB of free local space available for journal and logs")
    return PreflightResult(len(destination_folders), selectable, free, tuple(warnings))
