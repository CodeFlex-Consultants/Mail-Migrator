"""Domain-specific exception hierarchy for mail_migrator."""
from __future__ import annotations

import imaplib


class MailMigratorError(Exception):
    """Base exception for all domain-specific errors."""


def is_recoverable_imap_error(error: Exception) -> bool:
    """Canonical check for recoverable IMAP connection errors.
    
    Combines exception type checking with error message marker detection.
    Used by imap.py, folders.py, and other modules to determine if an IMAP
    operation can be retried after a connection error.
    """
    from .constants import IMAP_RECOVERABLE_ERROR_MARKERS, RECOVERABLE_IMAP_ERROR_TYPES
    if isinstance(error, (*RECOVERABLE_IMAP_ERROR_TYPES, imaplib.IMAP4.abort)):
        return True
    description = str(error).casefold()
    return any(marker in description for marker in IMAP_RECOVERABLE_ERROR_MARKERS)


class ConfigurationError(MailMigratorError):
    """Invalid configuration, profile, or CLI arguments."""


class AuthenticationError(MailMigratorError):
    """Credential, OAuth, or sign-in failures."""


class SavedPasswordRejected(AuthenticationError):
    """A cached password was explicitly rejected by the remote IMAP server."""


class ImapOperationError(MailMigratorError):
    """IMAP protocol-level failures (FETCH, SELECT, SEARCH)."""


class FolderMappingError(ImapOperationError):
    """Cannot resolve source-to-destination folder mapping."""


class FolderCreationError(ImapOperationError):
    """Destination folder CREATE failed or could not be confirmed."""


class UidValidityError(ImapOperationError):
    """Missing or changed UIDVALIDITY for a folder."""


class TransferError(MailMigratorError):
    """Message upload or transfer failures."""


class UploadError(TransferError):
    """One or more destination APPENDs failed."""


class VerificationError(TransferError):
    """Uploaded messages could not be independently verified on destination."""


class LedgerError(MailMigratorError):
    """SQLite journal consistency or binding failures."""


class LedgerConsistencyError(LedgerError):
    """Journal state machine violation or data integrity issue."""


class DestinationBindingError(LedgerError):
    """Ledger belongs to a different destination server/provider."""


class LockError(MailMigratorError):
    """Concurrent migration lock contention."""


class ProviderError(MailMigratorError):
    """Provider-specific protocol or extension failures."""
