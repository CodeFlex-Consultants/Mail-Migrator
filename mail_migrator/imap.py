"""Authenticated IMAP sessions and independently connected upload workers."""
from __future__ import annotations

import imaplib
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime
from threading import Lock, local
from time import monotonic
from typing import Any
from collections.abc import Callable

from imapclient import IMAPClient
from .adaptive_workers import ThroughputBasedScaler
from .auth import Authenticator, PasswordAuthenticator
from .config import MailboxSettings
from .constants import IMAP_TIMEOUT_SECONDS, RECONNECT_MAX_RETRIES, ADAPTIVE_INITIAL_WORKER_CAP, RECOVERABLE_IMAP_ERROR_TYPES
from .exceptions import AuthenticationError, SavedPasswordRejected

CONNECTION_MAX_AGE_SECONDS = 300.0

RECONNECTABLE_CONNECTION_ERRORS = (
    *RECOVERABLE_IMAP_ERROR_TYPES,
    imaplib.IMAP4.abort,
)


def _safe_logout(client: IMAPClient) -> None:
    try:
        client.logout()
    except Exception:
        pass


def connect(settings: MailboxSettings, authentication: Authenticator, *, purpose: str) -> IMAPClient:
    """Open an authenticated IMAP session, recovering one invalid cached password.

    The retry starts with a fresh socket: some IMAP providers close the original
    connection after rejecting a LOGIN. Network errors and non-credential server
    failures are not retried or mistaken for bad credentials.
    """
    print(f"Connecting to {purpose}: {settings.email} ({settings.host}:{settings.port})", flush=True)
    for _attempt in range(2):
        client = IMAPClient(settings.host, port=settings.port, ssl=True, timeout=IMAP_TIMEOUT_SECONDS)
        try:
            authentication.authenticate(client)
            return client
        except SavedPasswordRejected as exc:
            _safe_logout(client)
            if _attempt != 0 or not isinstance(authentication, PasswordAuthenticator):
                raise AuthenticationError(f"{purpose} credential recovery failed for {settings.email}") from exc
            print(f"{exc}. Enter the current app password to continue.")
            authentication.prompt_for_replacement()
        except Exception as exc:
            _safe_logout(client)
            raise AuthenticationError(
                f"{purpose} IMAP authentication failed for {settings.email} on {settings.host}: {exc}"
            ) from exc
    raise AssertionError("Unreachable: connect() retry loop should always return or raise")


class ReconnectingSession:
    """Preserve an existing session until a replacement connection succeeds.
    
    Automatically reconnects on connection failures for delegated operations.
    """

    _IDEMPOTENT_ATTRS = frozenset({
        "select_folder", "search", "fetch", "list_folders",
        "capabilities", "noop", "logout", "reconnect",
        "folder_exists", "getacl", "uidbatches",
    })
    _MUTATING_ATTRS = frozenset({
        "append", "multiappend", "move", "expunge", "flag", "unflag",
        "copy", "add_gmail_labels", "create_folder", "delete_folder",
        "rename_folder", "setacl",
    })
    _DELEGATED_ATTRS = _IDEMPOTENT_ATTRS | _MUTATING_ATTRS
    
    _RECONNECTABLE_ERRORS = RECONNECTABLE_CONNECTION_ERRORS

    def __init__(self, connection: IMAPClient, settings: MailboxSettings, authentication: Authenticator,
                 *, reconnect_purpose: str = "DESTINATION reconnect") -> None:
        self._connection = connection
        self._settings = settings
        self._authentication = authentication
        self._reconnect_purpose = reconnect_purpose
        self._selected_folder: str | None = None
        self._selected_readonly: bool = False

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name not in self._DELEGATED_ATTRS:
            raise AttributeError(f"ReconnectingSession has no attribute {name!r}")
        method = getattr(self._connection, name)
        if not callable(method):
            return method
        if name in self._IDEMPOTENT_ATTRS:
            if name == "select_folder":
                return self._wrap_select_folder(method)
            return self._wrap_with_reconnect(method)
        return method
    
    def _wrap_select_folder(self, method: Callable) -> Callable:
        """Wrap select_folder to track the selected folder for reconnection."""
        def wrapper(folder: str, *args: Any, **kwargs: Any) -> Any:
            result = method(folder, *args, **kwargs)
            self._selected_folder = folder
            readonly = args[0] if args else kwargs.get('readonly', False)
            self._selected_readonly = readonly
            return result
        return wrapper
    
    def _wrap_with_reconnect(self, method: Callable) -> Callable:
        """Wrap a method to automatically reconnect on connection failures."""
        method_name = method.__name__
        def wrapper(*args, **kwargs):
            max_retries = RECONNECT_MAX_RETRIES
            for attempt in range(max_retries):
                try:
                    current_method = getattr(self._connection, method_name)
                    return current_method(*args, **kwargs)
                except self._RECONNECTABLE_ERRORS as exc:
                    if attempt == max_retries - 1:
                        raise
                    print(f"  Connection lost ({exc}), reconnecting...", flush=True)
                    self.reconnect()
        return wrapper

    def reconnect(self) -> None:
        replacement = connect(self._settings, self._authentication, purpose=self._reconnect_purpose)
        if self._selected_folder is not None:
            replacement.select_folder(self._selected_folder, readonly=self._selected_readonly)
        original, self._connection = self._connection, replacement
        _safe_logout(original)

    def logout(self) -> None:
        self._connection.logout()


class ThreadLocalConnectionPool:
    """Thread-local IMAP connection caching with bulk teardown."""

    def __init__(self, factory: Callable[[], IMAPClient]) -> None:
        self._factory = factory
        self._local = local()
        self._clients: list[IMAPClient] = []
        self._lock = Lock()

    def get(self) -> IMAPClient:
        client = getattr(self._local, "client", None)
        client_time = getattr(self._local, "client_time", 0.0)
        
        if client is None or (monotonic() - client_time) > CONNECTION_MAX_AGE_SECONDS:
            if client is not None:
                self.evict()
            client = self._factory()
            self._local.client = client
            self._local.client_time = monotonic()
            with self._lock:
                self._clients.append(client)
        return client

    def evict(self) -> None:
        client = getattr(self._local, "client", None)
        if client is None:
            return
        self._local.client = None
        self._local.client_time = 0.0
        _safe_logout(client)
        with self._lock:
            try:
                self._clients.remove(client)
            except ValueError:
                pass

    def close(self) -> None:
        for client in self._clients:
            _safe_logout(client)
        self._clients.clear()


class ParallelUploader:
    """One IMAP session per worker; each new session gets a fresh OAuth token."""

    def __init__(self, settings: MailboxSettings, authenticator: Authenticator, workers: int,
                 *, adaptive: bool = False) -> None:
        self._settings = settings
        self._authenticator = authenticator
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="imap-upload")
        self._pool = ThreadLocalConnectionPool(
            lambda: connect(self._settings, self._authenticator, purpose="UPLOAD worker")
        )
        self._max_workers = workers
        initial_workers = min(workers, ADAPTIVE_INITIAL_WORKER_CAP) if adaptive else workers
        self._scaler = ThroughputBasedScaler(workers, initial_workers) if adaptive else None

    def _client(self) -> IMAPClient:
        return self._pool.get()

    def submit(self, folder: str, message: bytes, flags: tuple[bytes, ...], message_date: datetime | None) -> Future[None]:
        return self._executor.submit(self._append, folder, message, flags, message_date)

    def _append(self, folder: str, message: bytes, flags: tuple[bytes, ...], message_date: datetime | None) -> None:
        try:
            self._client().append(folder, message, flags=flags, msg_time=message_date)
        except RECONNECTABLE_CONNECTION_ERRORS:
            self._pool.evict()
            raise

    @property
    def active_workers(self) -> int:
        return self._scaler.active_workers if self._scaler else self._max_workers

    def warm_connections(self) -> None:
        """Pre-establish connections in executor threads before batch uploads.

        Submits no-op tasks to the executor so connections are created in the
        actual worker threads' local storage, amortizing setup cost across the batch.
        """
        def _warm_worker():
            self._pool.get()
            return True

        futures = [self._executor.submit(_warm_worker) for _ in range(self.active_workers)]
        for future in futures:
            try:
                future.result(timeout=30)
            except Exception:
                pass

    def upload_batch(self, folder: str, jobs: list[tuple[int, bytes, tuple[bytes, ...], datetime | None]]):
        """Bound pending futures instead of enqueuing unbounded messages.

        No APPEND is retried after a failure. An ambiguous server acknowledgement
        is reconciled on the next run by checking destination content.
        """
        from collections import deque
        from time import monotonic
        self.warm_connections()
        remaining = deque(jobs)
        pending: dict[Future, tuple[int, int]] = {}
        first_error = False
        completed = 0
        start = monotonic()
        while remaining or pending:
            while remaining and len(pending) < self.active_workers * 2:
                uid, raw, flags, timestamp = remaining.popleft()
                future = self.submit(folder, raw, flags, timestamp)
                pending[future] = (uid, len(raw))
            finished, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in finished:
                uid, size = pending.pop(future)
                try:
                    yield uid, size, future.result(), None
                    completed += 1
                except Exception as error:
                    first_error = True
                    yield uid, size, None, error
        if self._scaler:
            duration = monotonic() - start
            self._scaler.adjust(completed, duration, first_error)

    def close(self) -> None:
        self._executor.shutdown(wait=True)
        self._pool.close()
