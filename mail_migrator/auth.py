"""Mailbox-specific credentials; no provider logic in the migration engine."""
from __future__ import annotations

from dataclasses import dataclass, field
from getpass import getpass
from imaplib import IMAP4
import logging
import sys
import hashlib
import json
import os
from pathlib import Path
from threading import RLock
from typing import Protocol

from imapclient import IMAPClient
from .config import MailboxSettings
from .constants import (
    IMAP_ERROR_MARKERS, MSAL_CACHE_ID_LENGTH, MSAL_CACHE_DIR, MSAL_CACHE_FILE_PREFIX,
    MICROSOFT_AUTHORITY_URL, GOOGLE_FINGERPRINT_LENGTH, KEYRING_GOOGLE_SERVICE_PREFIX,
    GOOGLE_TOKEN_SUBDIR, MICROSOFT_IMAP_SCOPE, GOOGLE_MAIL_SCOPE,
    UNIX_OWNER_ONLY_MODE, UNIX_ALL_PERMS_MASK,
)
from .credentials import PasswordStore, system_password_store
from .exceptions import (
    AuthenticationError,
    ConfigurationError,
    SavedPasswordRejected,
)
from .utils import mkdir_private

logger = logging.getLogger(__name__)


class Authenticator(Protocol):
    def authenticate(self, client: IMAPClient) -> None: ...


def _is_invalid_password(error: IMAP4.error) -> bool:
    """Treat explicit authentication rejections differently from server outages.

    An IMAP server can return other NO responses during login (for example,
    Outlook's 'authenticated but not connected'). Those do not prove that the
    password is incorrect and must not invalidate a working saved credential.
    """
    response = str(error).casefold()
    if "authenticated but not connected" in response:
        return False
    return any(marker in response for marker in IMAP_ERROR_MARKERS)


def _stdin_is_interactive() -> bool:
    return sys.stdin.isatty()


@dataclass(slots=True)
class PasswordAuthenticator:
    email: str
    password: str = field(repr=False)
    mailbox: MailboxSettings | None = None
    store_after_success: PasswordStore | None = field(default=None, repr=False)
    loaded_from_store: bool = False

    def authenticate(self, client: IMAPClient) -> None:
        try:
            client.login(self.email, self.password)
        except IMAP4.error as exc:
            if self.loaded_from_store and _is_invalid_password(exc):
                if self.store_after_success is None or self.mailbox is None:
                    raise AuthenticationError("Saved credential cannot be managed without a secure store") from exc
                # Remove only credentials definitively rejected by the server.
                # Do not clear cached passwords on network or transient errors.
                self.store_after_success.delete(self.mailbox)
                self.password = ""
                self.loaded_from_store = False
                raise SavedPasswordRejected(
                    f"Stored IMAP password for {self.email} was rejected and cleared"
                ) from exc
            raise
        if self.store_after_success is not None and not self.loaded_from_store:
            if self.mailbox is None:
                raise AuthenticationError("Source mailbox settings missing for password storage")
            try:
                self.store_after_success.set(self.mailbox, self.password)
            except Exception as exc:
                # Credential persistence is not required to copy mail safely.
                # Never fall back to a plaintext file.
                print(f"WARNING: Source login succeeded but encrypted password storage failed: {exc}",
                      file=sys.stderr)
                print("WARNING: Password will not be saved. You will need to enter it again next time.",
                      file=sys.stderr)
            else:
                self.loaded_from_store = True
                print(f"Saved IMAP password for {self.email} in the system credential store.")

    def prompt_for_replacement(self) -> None:
        """Read a replacement only after the old credential has been invalidated."""
        replacement = getpass(f"New IMAP app password for {self.email}: ")
        if not replacement:
            raise ConfigurationError(f"An IMAP app password is required for {self.email}")
        self.password = replacement
        self.loaded_from_store = False


class MicrosoftAuthenticator:
    """MSAL with DPAPI-encrypted, account-scoped refresh-token persistence."""

    SCOPES = [MICROSOFT_IMAP_SCOPE]

    def __init__(self, settings: MailboxSettings) -> None:
        from msal import PublicClientApplication
        from msal_extensions import PersistedTokenCache
        from .platform_paths import platform_data_dir

        if not settings.client_id:
            raise ConfigurationError("Microsoft OAuth application client ID is missing")
        self.email = settings.email
        identity = f"{settings.client_id.casefold()}:{settings.email.casefold()}"
        cache_id = hashlib.sha256(identity.encode()).hexdigest()[:MSAL_CACHE_ID_LENGTH]
        if sys.platform == "win32":
            local_app_data = os.environ.get("LOCALAPPDATA")
            if not local_app_data:
                raise AuthenticationError("Secure Microsoft sign-in cache requires LOCALAPPDATA on Windows")
            location = Path(local_app_data) / MSAL_CACHE_DIR / f"{MSAL_CACHE_FILE_PREFIX}-{cache_id}.bin"
        else:
            location = platform_data_dir() / MSAL_CACHE_DIR / f"{MSAL_CACHE_FILE_PREFIX}-{cache_id}.bin"
        mkdir_private(location.parent, parents=True, exist_ok=True)
        persistence = _build_verified_encrypted_persistence(location)
        self._lock = RLock()
        self._application = PublicClientApplication(
            settings.client_id,
            authority=MICROSOFT_AUTHORITY_URL,
            token_cache=PersistedTokenCache(persistence),
        )

    def _token(self) -> str:
        with self._lock:
            for account in self._application.get_accounts(username=self.email):
                result = self._application.acquire_token_silent(self.SCOPES, account=account)
                if result and result.get("access_token"):
                    return str(result["access_token"])
            flow = self._application.initiate_device_flow(scopes=self.SCOPES)
            if "user_code" not in flow:
                error_msg = flow.get('error_description') or flow.get('error') or 'unknown error'
                raise AuthenticationError(f"Microsoft device sign-in unavailable: {error_msg}")
            print(f"Authenticate as {self.email}:\n{flow['message']}", flush=True)
            result = self._application.acquire_token_by_device_flow(flow)
            if "access_token" not in result:
                raise AuthenticationError(f"Microsoft sign-in failed: {result.get('error_description', result.get('error'))}")
            claims = result.get("id_token_claims") or {}
            username = claims.get("preferred_username") or claims.get("email")
            if username and username.casefold() != self.email.casefold():
                raise AuthenticationError(f"Signed in as {username} rather than {self.email}")
            return str(result["access_token"])

    def authenticate(self, client: IMAPClient) -> None:
        client.oauth2_login(self.email, self._token())


def _build_verified_encrypted_persistence(path: str | Path, *, strict: bool = True):
    """Build encrypted persistence and verify encryption is enabled.

    Args:
        path: File path for the encrypted token cache.
        strict: If True, raise AuthenticationError when encryption is unavailable.
                If False, log a warning and return None.
    """
    from msal_extensions import build_encrypted_persistence
    persistence = build_encrypted_persistence(str(path))
    if not persistence.is_encrypted:
        if strict:
            raise AuthenticationError(f"Refusing to persist unencrypted tokens in {Path(path).name}")
        logger.warning("Token file %s is not encrypted. Refusing to load.", Path(path).name)
        return None
    return persistence


def _google_token_file_path(email: str) -> tuple[Path, Path]:
    """Return (token_dir, token_file) for Google OAuth encrypted file cache."""
    token_dir = Path(os.environ.get('LOCALAPPDATA', Path.home())) / MSAL_CACHE_DIR / GOOGLE_TOKEN_SUBDIR
    email_hash = hashlib.sha256(email.encode()).hexdigest()[:16]
    token_file = token_dir / f'google_{email_hash}.bin'
    return token_dir, token_file


class GoogleAuthenticator:
    """Google desktop OAuth; refresh tokens are held by the system credential store."""

    SCOPES = [GOOGLE_MAIL_SCOPE]

    def __init__(self, settings: MailboxSettings) -> None:
        import keyring
        from .credentials import validate_keyring_backend_chain

        backend = keyring.get_keyring()
        try:
            validate_keyring_backend_chain(backend)
        except AuthenticationError as exc:
            raise AuthenticationError(
                f"Google OAuth requires a secure system credential store; {exc}"
            ) from exc
        if not settings.google_client_secrets_file:
            raise ConfigurationError("Google OAuth client secrets JSON is required")
        self.email = settings.email
        self.secrets_path = settings.google_client_secrets_file
        fingerprint = hashlib.sha256(self.secrets_path.read_bytes()).hexdigest()[:GOOGLE_FINGERPRINT_LENGTH]
        self.service = f"{KEYRING_GOOGLE_SERVICE_PREFIX}{fingerprint}"
        self._lock = RLock()

    def _token(self) -> str:
        import keyring
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow

        with self._lock:
            raw = keyring.get_password(self.service, self.email)
            if not raw:
                raw = self._load_token_from_file()
            credentials = Credentials.from_authorized_user_info(json.loads(raw), self.SCOPES) if raw else None
            if credentials and credentials.expired and credentials.refresh_token:
                credentials.refresh(Request())
            if not credentials or not credentials.valid:
                flow = InstalledAppFlow.from_client_secrets_file(str(self.secrets_path), self.SCOPES)
                print(f"Google sign-in required for {self.email}. Choose the correct account in the browser.")
                credentials = flow.run_local_server(port=0, open_browser=True)
            if not credentials.valid or not credentials.token:
                raise AuthenticationError("Google OAuth did not return a valid access token")
            token_json = credentials.to_json()
            try:
                keyring.set_password(self.service, self.email, token_json)
            except Exception:
                logger.warning(
                    "System credential store rejected Google OAuth token. "
                    "Falling back to encrypted file cache."
                )
                self._save_token_to_file(token_json)
            return credentials.token
    
    def _save_token_to_file(self, token_json: str) -> None:
        """Fallback: save Google OAuth token to DPAPI-encrypted file when keyring fails."""
        from .utils import mkdir_private
        token_dir, token_file = _google_token_file_path(self.email)
        mkdir_private(token_dir, parents=True, exist_ok=True)
        if sys.platform != 'win32':
            try:
                stat_info = token_dir.stat()
                if stat_info.st_mode & UNIX_ALL_PERMS_MASK != UNIX_OWNER_ONLY_MODE:
                    os.chmod(token_dir, UNIX_OWNER_ONLY_MODE)
            except FileNotFoundError:
                pass
        temp_file = token_file.with_suffix('.bin.tmp')
        persistence = _build_verified_encrypted_persistence(temp_file)
        try:
            persistence.save(token_json)
            temp_file.replace(token_file)
        except Exception:
            temp_file.unlink(missing_ok=True)
            raise
    
    def _load_token_from_file(self) -> str | None:
        """Fallback: load Google OAuth token from DPAPI-encrypted file when keyring fails."""
        token_dir, token_file = _google_token_file_path(self.email)
        legacy_file = token_dir / f'google_{hashlib.sha256(self.email.encode()).hexdigest()[:16]}.json'
        
        if not token_file.exists() and legacy_file.exists():
            temp_file = token_file.with_suffix('.bin.tmp')
            try:
                with open(legacy_file, encoding='utf-8') as f:
                    token_json = f.read()
                persistence = _build_verified_encrypted_persistence(temp_file)
                persistence.save(token_json)
                temp_file.replace(token_file)
                try:
                    legacy_file.unlink()
                except OSError as unlink_exc:
                    logger.warning("Failed to delete legacy token file %s: %s", legacy_file.name, unlink_exc)
                    logger.debug("Legacy file deletion failure details:", exc_info=True)
                logger.info("Migrated Google OAuth token from plaintext to encrypted storage")
                return token_json
            except Exception as exc:
                temp_file.unlink(missing_ok=True)
                logger.warning("Failed to migrate legacy token file %s: %s", legacy_file.name, exc)
                logger.debug("Migration failure details:", exc_info=True)
                return None
        
        if token_file.exists():
            logger.debug("Encrypted token file already exists, skipping migration")
        else:
            return None
        try:
            persistence = _build_verified_encrypted_persistence(token_file, strict=False)
            if persistence is None:
                return None
            return persistence.load()
        except Exception as exc:
            logger.warning("Failed to load Google OAuth token from encrypted file %s: %s", token_file.name, exc)
            logger.debug("Token load failure details:", exc_info=True)
            return None

    def authenticate(self, client: IMAPClient) -> None:
        client.oauth2_login(self.email, self._token())


def build_authenticator(
    settings: MailboxSettings,
    *,
    use_saved_password: bool = False,
    save_password: bool = False,
    update_password: bool = False,
    password_store: PasswordStore | None = None,
) -> Authenticator:
    if settings.auth == "microsoft_oauth":
        return MicrosoftAuthenticator(settings)
    if settings.auth == "google_oauth":
        return GoogleAuthenticator(settings)
    if settings.auth == "password":
        if update_password and not save_password:
            raise ConfigurationError("Updating a saved password requires save_password=True")
        vault = password_store
        if use_saved_password and vault is None:
            vault = system_password_store(required=False)
            if vault is None:
                print("WARNING: Secure system credential store unavailable. "
                      "This session will work, but source password cannot be remembered.", file=sys.stderr)
        password = None if update_password or not use_saved_password or vault is None else vault.get(settings)
        if password:
            print(f"Reusing saved IMAP password for {settings.email} from the system credential store.")
            return PasswordAuthenticator(
                settings.email, password, mailbox=settings,
                store_after_success=vault, loaded_from_store=True,
            )
        if not _stdin_is_interactive():
            raise ConfigurationError(
                f"Cannot prompt for IMAP password for {settings.email} in a non-interactive session. "
                "Set the password in the system credential store before running non-interactively."
            )
        password = getpass(f"IMAP app password for {settings.email}: ")
        if not password:
            raise ConfigurationError(f"An IMAP app password is required for {settings.email}")
        return PasswordAuthenticator(
            email=settings.email,
            password=password,
            mailbox=settings if save_password else None,
            store_after_success=vault if save_password else None,
        )
    raise ConfigurationError(f"Unsupported authentication mechanism: {settings.auth}")
