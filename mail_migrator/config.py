"""Validated migration configuration and provider-specific defaults."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Literal

from .constants import (
    DEFAULT_IMAP_PORT, DEFAULT_BATCH_SIZE, MIN_BATCH_SIZE, MAX_BATCH_SIZE,
    IMAP_PORT_MAX,
    OUTLOOK_IMAP_HOST, GMAIL_IMAP_HOST, VIRGIN_IMAP_HOST, JUNARA_IMAP_HOST,
)
from .exceptions import ConfigurationError
from .types import Provider

AuthMethod = Literal["microsoft_oauth", "password", "google_oauth"]

PROVIDER_HOSTS: dict[Provider, str] = {
    Provider.OUTLOOK: OUTLOOK_IMAP_HOST,
    Provider.GMAIL: GMAIL_IMAP_HOST,
    Provider.VIRGIN: VIRGIN_IMAP_HOST,
    Provider.JUNARA: JUNARA_IMAP_HOST,
}
DEFAULT_AUTH: dict[Provider, str] = {
    Provider.OUTLOOK: "microsoft_oauth",
    Provider.GMAIL: "password",
    Provider.VIRGIN: "password", Provider.JUNARA: "password", Provider.STANDARD: "password",
}


@dataclass(frozen=True, slots=True)
class MailboxSettings:
    email: str
    provider: Provider
    host: str
    port: int
    auth: AuthMethod
    client_id: str | None = None
    google_client_secrets_file: Path | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.email, str) or "@" not in self.email or " " in self.email:
            raise ConfigurationError("Each mailbox needs a valid email address")
        if not isinstance(self.host, str) or not self.host or any(c.isspace() for c in self.host):
            raise ConfigurationError("IMAP hostname must be present")
        if type(self.port) is not int or not 1 <= self.port <= IMAP_PORT_MAX:
            raise ConfigurationError(f"IMAP port must be between 1 and {IMAP_PORT_MAX}")
        if self.provider == Provider.OUTLOOK and self.auth != "microsoft_oauth":
            raise ConfigurationError("Outlook.com requires Microsoft OAuth2 authentication")
        if self.auth == "microsoft_oauth" and not self.client_id:
            raise ConfigurationError("Microsoft OAuth requires a client_id or microsoft_app.json")
        if self.auth == "google_oauth" and not self.google_client_secrets_file:
            raise ConfigurationError("Google OAuth requires google_client_secrets_file")
        if self.auth == "google_oauth" and self.provider != Provider.GMAIL:
            raise ConfigurationError("Google OAuth is only supported for Gmail")


@dataclass(frozen=True, slots=True)
class Settings:
    source: MailboxSettings
    destination: MailboxSettings
    batch_size: int = DEFAULT_BATCH_SIZE
    deduplicate_existing: bool = True
    gmail_all_mail: bool = True
    delete_after_copy: bool = False  # Opt-in: verified source MOVE to Trash, never EXPUNGE.

    def __post_init__(self) -> None:
        if self.source.email.casefold() == self.destination.email.casefold() and self.source.host.casefold() == self.destination.host.casefold():
            raise ConfigurationError("Source and destination cannot be the same mailbox")
        if type(self.batch_size) is not int or not MIN_BATCH_SIZE <= self.batch_size <= MAX_BATCH_SIZE:
            raise ConfigurationError(f"batch_size must be between {MIN_BATCH_SIZE} and {MAX_BATCH_SIZE}")
        if not isinstance(self.deduplicate_existing, bool) or not isinstance(self.gmail_all_mail, bool):
            raise ConfigurationError("Deduplication and Gmail All Mail options must be booleans")
        if not isinstance(self.delete_after_copy, bool):
            raise ConfigurationError("delete_after_copy must be a boolean")
        if self.delete_after_copy and self.source.provider == Provider.GMAIL:
            raise ConfigurationError("delete_after_copy is not supported for Gmail sources")

    def mailbox_pair_identity(self) -> str:
        return "\n".join((
            self.source.host.casefold(), self.source.email.casefold(),
            self.destination.host.casefold(), self.destination.email.casefold(),
        ))

    @classmethod
    def from_file(cls, path: Path, *, shared_app_path: Path | None = None) -> Settings:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ConfigurationError("Mailbox profile must be a JSON object")
        version = data.get('schema_version', 1)
        data = cls._migrate_config(data, version)
        if "source" not in data or "destination" not in data:
            raise ConfigurationError("Provide source and destination as JSON objects")
        options = {"batch_size", "deduplicate_existing", "gmail_all_mail", "delete_after_copy"}
        allowed = {"source", "destination"} | options | {'schema_version'}
        unexpected = set(data) - allowed
        if unexpected:
            raise ConfigurationError(f"Unrecognised profile settings: {', '.join(sorted(unexpected))}")
        shared_id = None
        if shared_app_path and shared_app_path.is_file():
            shared = json.loads(shared_app_path.read_text(encoding="utf-8-sig"))
            if not isinstance(shared, dict):
                raise ConfigurationError("Shared Microsoft application settings must be a JSON object")
            shared_id = shared.get("client_id")

        def mailbox(raw: dict[str, Any], *, prefix: str) -> MailboxSettings:
            permitted = {"email", "provider", "host", "port", "auth", "client_id", "google_client_secrets_file"}
            unexpected = set(raw) - permitted
            if unexpected:
                raise ConfigurationError(f"Unknown {prefix} mailbox keys: {', '.join(sorted(unexpected))}")
            raw_provider = raw.get("provider")
            if isinstance(raw_provider, Provider):
                provider = raw_provider
            elif raw_provider:
                provider = Provider(str(raw_provider).lower())
            else:
                provider = _infer_provider(raw.get("host", ""), raw.get("email", ""))
            if provider not in DEFAULT_AUTH:
                raise ConfigurationError(f"Unknown {prefix} provider {provider!r}; use 'generic' for another IMAP host")
            auth = str(raw.get("auth") or DEFAULT_AUTH[provider]).lower()
            if auth not in ("password", "microsoft_oauth", "google_oauth"):
                raise ConfigurationError(f"Unknown {prefix} authentication mechanism: {auth}")
            client_id = raw.get("client_id") or (shared_id if auth == "microsoft_oauth" else None)
            if isinstance(client_id, str) and client_id.startswith(("YOUR_CLIENT_ID", "PASTE_YOUR_")):
                client_id = shared_id
            secrets = raw.get("google_client_secrets_file")
            if secrets:
                secrets = (path.parent / str(secrets)).resolve()
                if not secrets.is_relative_to(path.parent.resolve()):
                    raise ConfigurationError(
                        f"Google OAuth client secrets file must be within config directory: {secrets}"
                    )
                if not secrets.is_file():
                    raise ConfigurationError(f"Google OAuth client secrets not found: {secrets}")
            return MailboxSettings(
                email=raw.get("email", ""), provider=provider,
                host=raw.get("host") or PROVIDER_HOSTS.get(provider, ""),
                port=raw.get("port", DEFAULT_IMAP_PORT), auth=auth,
                client_id=client_id, google_client_secrets_file=secrets,
            )

        if not isinstance(data.get("source"), dict) or not isinstance(data.get("destination"), dict):
            raise ConfigurationError("Provide source and destination as JSON objects")
        source = mailbox(data["source"], prefix="source")
        target = mailbox(data["destination"], prefix="destination")
        return cls(source=source, destination=target, **{k: v for k, v in data.items() if k in options})

    @staticmethod
    def _migrate_config(data: dict[str, Any], version: int) -> dict[str, Any]:
        """Migrate configuration schema to the current version."""
        CURRENT_VERSION = 1
        if version > CURRENT_VERSION:
            raise ConfigurationError(
                f"Configuration schema version {version} is newer than supported version {CURRENT_VERSION}. "
                "Please upgrade Mail Migrator."
            )
        if version < 1:
            raise ConfigurationError(
                f"Configuration schema version {version} is not supported. "
                "Please create a new configuration file using config.example.json as a template."
            )
        return data


def _infer_provider(host: str, email: str) -> Provider:
    domain = (host or "").lower()
    if not domain and email.lower().endswith("@gmail.com"):
        return Provider.GMAIL
    return next((p for p, h in PROVIDER_HOSTS.items() if h == domain), Provider.STANDARD)
