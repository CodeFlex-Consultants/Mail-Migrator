"""Shared utility functions."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
import csv
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time

from .constants import SQLITE_BUSY_TIMEOUT_MS, SQLITE_CACHE_SIZE_KB, SQLITE_WAL_AUTOCHECKPOINT, SQLITE_MMAP_SIZE

__all__ = [
    "chunks", "lru_evict", "retry_until_clear", "restrict_file_to_owner",
    "restrict_directory_to_owner", "mkdir_private",
    "open_private_file", "write_private_text", "write_private_bytes", "write_private_csv",
    "sanitize_csv_field", "secure_sqlite_connect", "restrict_sqlite_journal_permissions",
    "configure_sqlite_pragmas",
]

logger = logging.getLogger(__name__)


def chunks[T](items: Sequence[T], size: int) -> Iterable[Sequence[T]]:
    """Yield successive non-overlapping chunks of items."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


def lru_evict(
    data_dict: dict,
    access_order: OrderedDict,
    max_size: int,
    cleanup: Callable[[object, object], None] | None = None,
) -> None:
    """Evict least-recently-used entries from data_dict until len <= max_size.

    Uses access_order (an OrderedDict tracking insertion/access order) to determine
    eviction order. Optionally calls cleanup(key, value) for each evicted entry.
    """
    while len(data_dict) > max_size and access_order:
        oldest_key, oldest_value = access_order.popitem(last=False)
        data_dict.pop(oldest_key, None)
        if cleanup is not None and oldest_value is not None:
            cleanup(oldest_key, oldest_value)


def retry_until_clear[T](
    check_fn: Callable[[], Sequence[T]],
    delays: Sequence[float],
    *,
    before_retry: Callable[[], None] | None = None,
) -> Sequence[T]:
    """Retry a check function with delays until it returns an empty sequence.
    
    Args:
        check_fn: Function that returns remaining items (empty = all clear)
        delays: Sequence of delay values (seconds) between retries
        before_retry: Optional function to call before each retry
    
    Returns:
        The final result from check_fn (empty if all clear, non-empty if retries exhausted)
    """
    remaining: Sequence[T] = check_fn()
    for delay in delays:
        if not remaining:
            return remaining
        if delay:
            time.sleep(delay)
        if before_retry is not None:
            before_retry()
        remaining = check_fn()
    return remaining


def _apply_windows_acl(path: Path, access_mask: int, path_type: str) -> None:
    """Apply Windows ACL to restrict access to owner, Administrators, and SYSTEM.
    
    Args:
        path: Path to the file or directory
        access_mask: The access mask to grant (e.g., FILE_GENERIC_READ|FILE_GENERIC_WRITE for files,
                    FILE_ALL_ACCESS for directories)
        path_type: "file" or "directory" for error messages
    """
    try:
        import win32security
        import win32api
        
        token = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(),
            win32security.TOKEN_QUERY
        )
        user_sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        
        dacl = win32security.ACL()
        
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, access_mask, user_sid)
        
        administrators_sid = win32security.ConvertStringSidToSid("S-1-5-32-544")
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, access_mask, administrators_sid)
        
        system_sid = win32security.ConvertStringSidToSid("S-1-5-18")
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, access_mask, system_sid)
        
        win32security.SetNamedSecurityInfo(
            str(path), win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            None, None, dacl, None
        )
    except ImportError as error:
        raise OSError(
            f"pywin32 is required on Windows to restrict {path_type} permissions for {path}. "
            "Install with: pip install pywin32"
        ) from error
    except Exception as error:
        raise OSError(
            f"Failed to restrict {path_type} {path} to owner-only access: {error}. "
            f"{path_type.capitalize()} would be accessible to other users/processes on this machine."
        ) from error


def restrict_file_to_owner(path: Path) -> None:
    """Restrict file access to owner, Administrators, and SYSTEM on Windows using ACLs.
    
    On Unix, file permissions are set at creation time (0o600).
    On Windows, this function applies ACLs to restrict access to the owner, 
    Local Administrators group, and SYSTEM account. This ensures administrative
    recovery paths and system operations (backup, antivirus) can access the file.
    Raises an exception if ACL application fails to prevent insecure files.
    """
    if sys.platform != 'win32':
        return
    import ntsecuritycon
    access_mask = ntsecuritycon.FILE_GENERIC_READ | ntsecuritycon.FILE_GENERIC_WRITE
    _apply_windows_acl(path, access_mask, "file")


def restrict_directory_to_owner(path: Path) -> None:
    """Restrict directory access to owner, Administrators, and SYSTEM on Windows using ACLs.
    
    On Unix, directory permissions are set at creation time (0o700).
    On Windows, this function applies ACLs to restrict access to the owner, 
    Local Administrators group, and SYSTEM account. Directories require FILE_ALL_ACCESS
    to allow file creation, deletion, and traversal within the directory.
    Raises an exception if ACL application fails to prevent insecure directories.
    """
    if sys.platform != 'win32':
        return
    import ntsecuritycon
    access_mask = ntsecuritycon.FILE_ALL_ACCESS
    _apply_windows_acl(path, access_mask, "directory")


def mkdir_private(path: Path, *, parents: bool = False, exist_ok: bool = False) -> None:
    """Create a directory with owner-only permissions.
    
    On Windows, applies ACLs to restrict access to owner, Administrators, and SYSTEM.
    On Unix, creates the directory with 0o700 permissions.
    
    When parents=True, all newly-created intermediate directories are also restricted.
    
    Note: On Windows, there is a small TOCTOU window between directory creation and
    ACL application. This is acceptable for the use case as the window is very small
    and the directories are typically created in user-specific locations.
    
    Raises OSError if directory creation or permission restriction fails.
    """
    if parents:
        existing_parent = path
        while not existing_parent.exists():
            existing_parent = existing_parent.parent
        
        dirs_to_create = []
        current = path
        while current != existing_parent:
            dirs_to_create.append(current)
            current = current.parent
        
        for dir_to_create in reversed(dirs_to_create):
            try:
                dir_to_create.mkdir(parents=False, exist_ok=exist_ok)
                if sys.platform == 'win32':
                    restrict_directory_to_owner(dir_to_create)
                else:
                    os.chmod(dir_to_create, 0o700)
            except FileExistsError:
                if not exist_ok:
                    raise
            except OSError as exc:
                raise OSError(
                    f"Failed to create private directory {dir_to_create}: {exc}"
                ) from exc
    else:
        try:
            path.mkdir(parents=False, exist_ok=exist_ok)
            if sys.platform == 'win32':
                restrict_directory_to_owner(path)
            else:
                os.chmod(path, 0o700)
        except FileExistsError:
            if not exist_ok:
                raise
        except OSError as exc:
            raise OSError(
                f"Failed to create private directory {path}: {exc}"
            ) from exc


def _create_windows_security_attributes(access_mask: int) -> tuple:
    """Create Windows SECURITY_ATTRIBUTES with ACL.
    
    Args:
        access_mask: The access mask to grant
    
    Returns (SECURITY_ATTRIBUTES, buffer) tuple. The buffer must be kept alive
    for the lifetime of the SECURITY_ATTRIBUTES.
    """
    import ctypes
    import ctypes.wintypes
    import win32security
    import win32api
    
    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", ctypes.wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", ctypes.wintypes.BOOL),
        ]
    
    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(),
        win32security.TOKEN_QUERY
    )
    user_sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    
    dacl = win32security.ACL()
    dacl.AddAccessAllowedAce(
        win32security.ACL_REVISION,
        access_mask,
        user_sid
    )
    
    sd = win32security.SECURITY_DESCRIPTOR()
    sd.SetSecurityDescriptorDacl(1, dacl, 0)
    
    advapi32 = ctypes.windll.advapi32
    advapi32.MakeSelfRelativeSD.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.wintypes.DWORD),
    ]
    advapi32.MakeSelfRelativeSD.restype = ctypes.wintypes.BOOL
    
    sd_length = sd.GetLength()
    sd_buffer = ctypes.create_string_buffer(sd_length)
    length_var = ctypes.wintypes.DWORD(sd_length)
    
    if not advapi32.MakeSelfRelativeSD(
        ctypes.c_void_p(id(sd)),
        sd_buffer,
        ctypes.byref(length_var)
    ):
        raise ctypes.WinError()
    
    sa = SECURITY_ATTRIBUTES()
    sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
    sa.lpSecurityDescriptor = ctypes.addressof(sd_buffer)
    sa.bInheritHandle = 0
    
    return sa, sd_buffer


def _create_windows_file_with_acl(path: Path, create_access: int, os_flags: int = 0) -> int:
    """Create a file on Windows with owner-only ACLs at creation time.

    Returns an OS file descriptor. Raises OSError on failure.
    """
    import ctypes
    import ctypes.wintypes
    import msvcrt
    import ntsecuritycon

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = ctypes.wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        ctypes.wintypes.LPCWSTR, ctypes.wintypes.DWORD, ctypes.wintypes.DWORD,
        ctypes.c_void_p, ctypes.wintypes.DWORD, ctypes.wintypes.DWORD, ctypes.wintypes.HANDLE,
    ]
    kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    kernel32.CloseHandle.restype = ctypes.wintypes.BOOL
    CREATE_NEW = 1
    FILE_ATTRIBUTE_NORMAL = 0x80

    access_mask = ntsecuritycon.FILE_GENERIC_READ | ntsecuritycon.FILE_GENERIC_WRITE
    sa, _buffer = _create_windows_security_attributes(access_mask)
    handle = kernel32.CreateFileW(
        str(path),
        create_access,
        0,
        ctypes.byref(sa),
        CREATE_NEW,
        FILE_ATTRIBUTE_NORMAL,
        0,
    )
    if handle is None or handle == ctypes.wintypes.HANDLE(-1).value:
        raise ctypes.WinError()
    return msvcrt.open_osfhandle(handle, os_flags)


def open_private_file(path: Path, mode: str) -> int:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if sys.platform == 'win32':
        if 'b' in mode:
            flags |= os.O_BINARY
        try:
            GENERIC_WRITE = 0x40000000
            fd = _create_windows_file_with_acl(path, GENERIC_WRITE, flags)
            return fd
        except (ImportError, OSError, AttributeError):
            fd = os.open(path, flags, 0o600)
            try:
                restrict_file_to_owner(path)
            except Exception:
                os.close(fd)
                try:
                    path.unlink()
                except OSError:
                    pass
                raise
            return fd
    return os.open(path, flags, 0o600)


def write_private_text(path: Path, data: str) -> None:
    fd = open_private_file(path, 'w')
    with os.fdopen(fd, 'w', encoding='utf-8') as output:
        output.write(data)


def write_private_bytes(path: Path, data: bytes, *, defer_fsync: bool = False) -> None:
    fd = open_private_file(path, 'wb')
    with os.fdopen(fd, 'wb') as output:
        output.write(data)
        output.flush()
        if not defer_fsync:
            os.fsync(output.fileno())


def write_private_csv(path: Path, rows: list[tuple]) -> None:
    fd = open_private_file(path, 'w')
    with os.fdopen(fd, 'w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.writer(stream)
        for row in rows:
            writer.writerow(tuple(sanitize_csv_field(cell) for cell in row))


def sanitize_csv_field(value: object) -> str | object:
    """Sanitize a value for CSV output to prevent formula injection (CWE-1236).
    
    Spreadsheet applications interpret cells starting with =, +, -, or @ as formulas.
    Prefix such values with a single quote to force text interpretation.
    Also covers full-width (double-byte) variants per OWASP guidance.
    Strips leading whitespace/control characters before checking, as Excel trims
    these before formula evaluation (see GHSA-xrwp-2gph-985x).
    """
    if not isinstance(value, str):
        return value
    stripped = value.lstrip(" \t\r\n\v\0")
    if stripped and stripped[0] in ('=', '+', '-', '@',
                                     '\uff1d', '\uff0b', '\uff0d', '\uff20'):
        return "'" + value
    return value


def secure_sqlite_connect(path: Path) -> sqlite3.Connection:
    """Create a SQLite database file with owner-only access restrictions.
    
    On Windows, uses CreateFileW with explicit security attributes to set ACLs
    at creation time, preventing other users/processes from accessing the database.
    On Unix, creates the file with 0o600 permissions.
    
    Raises OSError if file creation or permission restriction fails.
    """
    if not path.exists():
        try:
            if sys.platform == 'win32':
                try:
                    GENERIC_READ = 0x80000000
                    GENERIC_WRITE = 0x40000000
                    handle_fd = _create_windows_file_with_acl(path, GENERIC_READ | GENERIC_WRITE)
                    os.close(handle_fd)
                except (ImportError, OSError, AttributeError):
                    fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
                    os.close(fd)
                    restrict_file_to_owner(path)
            else:
                fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
                os.close(fd)
        except FileExistsError:
            pass
    try:
        return sqlite3.connect(str(path))
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "disk" in msg or "full" in msg or "i/o" in msg:
            raise OSError(
                f"Cannot open SQLite database at {path}: {exc}. "
                "Check disk space and file permissions."
            ) from exc
        raise


def restrict_sqlite_journal_permissions(path: Path) -> None:
    """Restrict WAL/SHM journal files to owner-only access.
    
    NOTE: SQLite creates WAL/SHM files lazily during the first write transaction
    (e.g., CREATE TABLE, schema migration). This function must be called AFTER
    the initial commit that creates these files, not before. Calling it before
    the files exist is a no-op (the function skips non-existent files).
    
    Race window: Between schema creation and this call, journal files exist with
    default system permissions. Mitigating controls: the state directory is
    owner-only, and the window is very short (schema creation only). This is a
    SQLite limitation - WAL/SHM files cannot be pre-created with custom permissions.
    
    Raises OSError on failure to prevent insecure journal files.
    """
    for suffix in ("-wal", "-shm"):
        journal_path = Path(str(path) + suffix)
        if not journal_path.exists():
            continue
        if sys.platform == 'win32':
            restrict_file_to_owner(journal_path)
        else:
            try:
                os.chmod(journal_path, 0o600)
            except OSError as exc:
                raise OSError(
                    f"Could not restrict journal file {journal_path} to owner-only: {exc}. "
                    "Journal file would be accessible to other users/processes."
                ) from exc


def configure_sqlite_pragmas(conn: sqlite3.Connection, *, extended: bool = False) -> None:
    """Apply standard SQLite PRAGMA settings for WAL-mode durability and performance.

    Args:
        conn: SQLite connection to configure.
        extended: When True, applies additional tuning for large databases
                  (cache_size, wal_autocheckpoint, mmap_size).

    Note: secure_delete=ON with WAL mode does not immediately zero deleted content.
    Old content persists in the WAL file until checkpoint. For truly secure deletes,
    consider periodic PRAGMA wal_checkpoint(TRUNCATE) or journal_mode=delete.
    """
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA secure_delete=ON")
    conn.execute("PRAGMA trusted_schema=OFF")
    if extended:
        conn.execute(f"PRAGMA cache_size=-{SQLITE_CACHE_SIZE_KB}")
        conn.execute(f"PRAGMA wal_autocheckpoint={SQLITE_WAL_AUTOCHECKPOINT}")
        conn.execute(f"PRAGMA mmap_size={SQLITE_MMAP_SIZE}")
