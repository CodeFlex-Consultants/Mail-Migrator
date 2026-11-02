"""Domain value objects and type definitions."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Settings
    from .index_store import IndexStore

__all__ = [
    "IndexContext",
    "Provider",
    "TransferState",
]


@dataclass(frozen=True)
class IndexContext:
    """Context for destination index persistence.
    
    Packages the index store and destination identifiers together to avoid
    passing them as separate parameters through the call chain.
    """
    store: IndexStore | None
    destination_host: str
    destination_email: str

    @classmethod
    def from_settings(cls, settings: Settings, index_store: IndexStore | None) -> IndexContext | None:
        """Create an IndexContext from settings and an optional index store.
        
        Returns None if index_store is None, otherwise constructs the context
        with destination identifiers from settings.
        """
        if index_store is None:
            return None
        return cls(
            store=index_store,
            destination_host=settings.destination.host,
            destination_email=settings.destination.email,
        )


class Provider(StrEnum):
    OUTLOOK = "outlook"
    GMAIL = "gmail"
    VIRGIN = "virgin"
    JUNARA = "junara"
    STANDARD = "standard"


class TransferState(StrEnum):
    """Transfer state machine states for message migration."""
    UPLOADING = "uploading"
    ACKNOWLEDGED = "acknowledged"
    VERIFIED = "verified"
