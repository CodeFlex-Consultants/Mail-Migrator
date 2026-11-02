"""Resumable, read-only EML backup of source folders before destructive operations."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from .config import Settings
from .folders import is_noselect_folder, open_source_folder
from .identity import fetch_raw_messages_strict
from .providers import source_policy
from .progress import ConsoleProgress
from .constants import BACKUP_FETCH_BATCH, FOLDER_NAME_MAX_LENGTH, FOLDER_FINGERPRINT_LENGTH, BACKUP_FSYNC_BATCH, IMAP_FETCH_BODY_PEEK
from .exceptions import ConfigurationError
from .utils import chunks, write_private_text, write_private_bytes, mkdir_private


@dataclass(frozen=True, slots=True)
class BackupResult:
    files_written: int
    already_present: int
    total_bytes: int


def _folder_dir(root: Path, name: str) -> Path:
    # Use a hash suffix to avoid collisions in sanitised or case-insensitive
    # folder names, including on NTFS; no IMAP path traversal is permitted.
    clean = re.sub(r'[^a-zA-Z0-9._ -]+', '_', name).strip('. ')[:FOLDER_NAME_MAX_LENGTH] or 'folder'
    fingerprint = sha256(name.encode('utf-8')).hexdigest()[:FOLDER_FINGERPRINT_LENGTH]
    return root / f'{clean}-{fingerprint}'


def backup_source(settings: Settings, source: Any, root: Path,
                  *, progress: ConsoleProgress | None = None) -> BackupResult:
    mkdir_private(root, parents=True, exist_ok=True)
    identity_path = root / '.mail-migrator-source.json'
    identity = {'source_email': settings.source.email.casefold(),
                'source_host': settings.source.host.casefold()}
    if identity_path.exists():
        if json.loads(identity_path.read_text(encoding='utf-8')) != identity:
            raise ConfigurationError('EML backup directory belongs to a different source mailbox')
    else:
        write_private_text(identity_path, json.dumps(identity, indent=2))
    policy = source_policy(settings.source.provider)
    written = existing = byte_count = 0
    manifest = {'source': settings.source.email, 'host': settings.source.host,
                'format': 'RFC822/EML', 'folders': {}}
    for flags, _delimiter, folder in policy.ordered_folders(source.list_folders()):
        if is_noselect_folder(flags):
            continue
        info = (flags, _delimiter, folder)
        if policy.should_skip(info, include_all_mail=settings.gmail_all_mail):
            continue
        folder_written = folder_existing = 0
        folder_root = _folder_dir(root, folder)
        mkdir_private(folder_root, parents=True, exist_ok=True)
        validity, uids = open_source_folder(source, folder)
        manifest['folders'][folder] = {'uidvalidity': validity,
                                      'path': folder_root.name, 'count': len(uids)}
        if not uids and progress is not None:
            progress.backup_batch(folder, scanned=0, total=0, written=0, existing=0)
        pending_fsync: list[Path] = []
        scanned = 0
        for batch in chunks(uids, BACKUP_FETCH_BATCH):
            fetched = source.fetch(batch, [IMAP_FETCH_BODY_PEEK])
            raw_messages = fetch_raw_messages_strict(fetched, batch, folder)
            for uid, raw in raw_messages.items():
                path = folder_root / f'{validity}-{uid}.eml'
                byte_count += len(raw)
                if path.exists():
                    existing += 1
                    folder_existing += 1
                    continue
                temp = path.with_suffix('.eml.partial')
                if temp.exists():
                    temp.unlink()
                try:
                    write_private_bytes(temp, raw, defer_fsync=True)
                    os.replace(temp, path)
                    pending_fsync.append(path)
                    if len(pending_fsync) >= BACKUP_FSYNC_BATCH:
                        _batch_fsync(pending_fsync)
                        pending_fsync.clear()
                finally:
                    if temp.exists():
                        temp.unlink()
                written += 1
                folder_written += 1
            if pending_fsync:
                _batch_fsync(pending_fsync)
                pending_fsync.clear()
            scanned += len(batch)
            if progress is not None:
                progress.backup_batch(folder, scanned=scanned, total=len(uids),
                                      written=folder_written, existing=folder_existing)
    manifest_path = root / 'manifest.json'
    temp_manifest = root / 'manifest.json.partial'
    write_private_text(temp_manifest, json.dumps(manifest, indent=2, sort_keys=True))
    os.replace(temp_manifest, manifest_path)
    return BackupResult(written, existing, byte_count)


def _batch_fsync(paths: list[Path]) -> None:
    for path in paths:
        if sys.platform != 'win32':
            fd = os.open(path, os.O_RDONLY)
        else:
            fd = os.open(path, os.O_RDWR)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
