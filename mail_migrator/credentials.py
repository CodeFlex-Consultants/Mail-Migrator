"""Encrypted system credential store for IMAP app passwords.

No credentials are written to profile JSON, SQLite, or an unencrypted fallback.
"""
from __future__ import annotations

from hashlib import sha256
from typing import Protocol

from .config import MailboxSettings
from .constants import ENDPOINT_ID_LENGTH, KEYRING_IMAP_SERVICE_PREFIX
from .exceptions import AuthenticationError, ConfigurationError

_SECURE_BACKEND_PATTERNS = frozenset({"winvault", "keychain", "secretstorage", "chainer"})
_INSECURE_BACKEND_PATTERNS = frozenset({"fail", "plaintext", "null", "uncrypted"})


def validate_keyring_backend(backend_name: str) -> None:
    backend_lower = backend_name.lower()
    if any(pattern in backend_lower for pattern in _INSECURE_BACKEND_PATTERNS):
        raise AuthenticationError(
            f"System credential store backend {backend_name!r} is not secure; "
            "refusing to store credentials"
        )
    if not any(pattern in backend_lower for pattern in _SECURE_BACKEND_PATTERNS):
        raise AuthenticationError(
            f"Unrecognised credential store backend {backend_name!r}; "
            "refusing to store credentials"
        )


def validate_keyring_backend_chain(backend: object) -> None:
    """Validate a keyring backend and all backends it wraps.

    ChainerBackend chains multiple backends and tries them in priority order.
    If a secure backend fails, it falls back to the next one, which could be
    insecure (e.g., PlaintextKeyring). This function inspects the chain to
    ensure all wrapped backends are secure.
    """
    backend_name = type(backend).__name__
    validate_keyring_backend(backend_name)
    if hasattr(backend, 'backends'):
        for sub_backend in backend.backends:
            sub_name = type(sub_backend).__name__
            validate_keyring_backend(sub_name)


class PasswordStore(Protocol):
    def get(self, mailbox: MailboxSettings) -> str | None: ...
    def set(self, mailbox: MailboxSettings, password: str) -> None: ...
    def delete(self, mailbox: MailboxSettings) -> bool: ...


class SystemCredentialStore:
    """Store an individual secret per IMAP endpoint and mailbox identity.

    Uses the platform's secure credential backend:
    - Windows: Windows Credential Manager (WinVaultKeyring)
    - macOS: Keychain
    - Linux: Secret Service (via secretstorage package)

    Refuses to use an unencrypted or unknown backend.
    """

    def __init__(self) -> None:
        import keyring

        backend = keyring.get_keyring()
        validate_keyring_backend_chain(backend)
        self._keyring = keyring

    @staticmethod
    def _identity(mailbox: MailboxSettings) -> tuple[str, str]:
        endpoint = f"{mailbox.host.casefold()}:{mailbox.port}"
        endpoint_id = sha256(endpoint.encode("utf-8")).hexdigest()[:ENDPOINT_ID_LENGTH]
        return f"{KEYRING_IMAP_SERVICE_PREFIX}{endpoint_id}", mailbox.email.casefold()

    def get(self, mailbox: MailboxSettings) -> str | None:
        service, username = self._identity(mailbox)
        return self._keyring.get_password(service, username)

    def set(self, mailbox: MailboxSettings, password: str) -> None:
        if not password:
            raise ConfigurationError("Cannot save an empty IMAP password")
        service, username = self._identity(mailbox)
        self._keyring.set_password(service, username, password)

    def delete(self, mailbox: MailboxSettings) -> bool:
        service, username = self._identity(mailbox)
        if self._keyring.get_password(service, username) is None:
            return False
        self._keyring.delete_password(service, username)
        return True





def system_password_store(*, required: bool = False) -> PasswordStore | None:
    """Use the secure system vault, or return None if unavailable.

    Explicit requests to save/change credentials fail closed, never using an
    unencrypted keyring backend.
    """
    try:
        return SystemCredentialStore()
    except (ImportError, AuthenticationError) as exc:
        if required:
            raise AuthenticationError(f"Secure source-password storage unavailable: {exc}") from exc
        return None



