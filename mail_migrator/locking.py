"""Nonblocking OS-level migration lock shared by every profile in one user session."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
from collections.abc import Iterator
import sys

from .config import Settings
from .exceptions import LockError
from .platform_paths import platform_data_dir


@contextmanager
def migration_lock(settings: Settings, *, directory: Path | None = None) -> Iterator[Path]:
    identity = settings.mailbox_pair_identity()
    lock_root = directory or platform_data_dir() / 'MailMigrator' / 'locks'
    lock_root.mkdir(parents=True, exist_ok=True)
    if sys.platform != 'win32':
        try:
            os.chmod(lock_root, 0o700)
        except OSError:
            pass
    path = lock_root / (sha256(identity.encode()).hexdigest() + '.lock')
    try:
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as error:
        raise LockError(f'Cannot create lock file: {error}') from error
    try:
        handle = os.fdopen(fd, 'r+b')
    except BaseException:
        os.close(fd)
        raise
    with handle:
        try:
            handle.seek(0)
            if handle.read(1) == b'':
                handle.seek(0)
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            import errno
            if error.errno in (errno.EACCES, errno.EAGAIN):
                raise LockError('Another migration of these two mailboxes is already running') from error
            raise LockError(f'Cannot acquire mailbox lock: {error}') from error
        try:
            yield path
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
