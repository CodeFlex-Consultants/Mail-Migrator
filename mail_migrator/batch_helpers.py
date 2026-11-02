"""Shared batch processing helpers to reduce duplication across modules."""
from __future__ import annotations

from typing import Any
from collections.abc import Iterable

from .config import Settings
from .identity import ExistingMailboxIndex, fetch_raw_messages_strict, message_payload_digest, FULL_MESSAGE_PEEK
from .ledger import CopyLedger, make_state_record
from .constants import UPLOAD_VERIFY_BATCH, DEFAULT_FLUSH_THRESHOLD
from .types import TransferState
from .utils import chunks


class BatchStateRecorder:
    """Context manager for accumulating and flushing batch state records.

    Encapsulates the pattern of accumulating state records during batch processing
    and flushing them to the ledger at appropriate intervals or on exit.
    """

    def __init__(self, settings: Settings, ledger: CopyLedger, *, flush_threshold: int = DEFAULT_FLUSH_THRESHOLD) -> None:
        self._settings = settings
        self._ledger = ledger
        self._flush_threshold = flush_threshold
        self._states: list = []

    def add(self, source_folder: str, uidvalidity: int, uid: int, target_folder: str,
            digest: bytes | None, target_uidvalidity: int | None = None, target_uid: int | None = None,
            *, status: TransferState = TransferState.VERIFIED) -> None:
        """Add a state record to the batch."""
        digest_hex = digest.hex() if digest is not None else None
        self._states.append(make_state_record(
            source_folder, uidvalidity, uid, target_folder,
            status, digest_hex, target_uidvalidity, target_uid
        ))
        if len(self._states) >= self._flush_threshold:
            self.flush()

    def flush(self) -> None:
        """Flush accumulated states to the ledger."""
        if self._states:
            self._ledger.record_upload_state_batch(self._settings, self._states)
            self._states.clear()

    def __enter__(self) -> BatchStateRecorder:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.flush()


class VerifiedMessageBatch:
    """Iterator that fetches, extracts, and prepares messages against an index.

    Encapsulates the fetch-extract-prepare pipeline shared by audit and source
    cleanup. Yields every fetched message as
    (uid, raw_message, (signature | None, payload_digest)); signature is None
    when the message has no parseable transport-stable identity, so callers can
    apply their own fallback handling.
    """

    def __init__(self, source: Any, folder: str, uids: list[int], index: ExistingMailboxIndex,
                 *, refresh_index: bool = True) -> None:
        self._source = source
        self._folder = folder
        self._uids = uids
        self._index = index
        self._refresh_index = refresh_index

    def __iter__(self) -> Iterable[tuple[int, bytes, tuple[tuple[str, str, str, str] | None, bytes]]]:
        if self._refresh_index:
            self._index.refresh_new_messages()
        for batch in chunks(self._uids, UPLOAD_VERIFY_BATCH):
            fetched = self._source.fetch(batch, [FULL_MESSAGE_PEEK])
            raw_messages = fetch_raw_messages_strict(fetched, batch, self._folder)
            signatures_by_raw = self._index.prepare_for_batch(raw_messages.values(), refresh=False)
            for uid, raw in raw_messages.items():
                yield uid, raw, (signatures_by_raw.get(raw), message_payload_digest(raw))
