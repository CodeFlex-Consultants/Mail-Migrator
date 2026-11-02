"""Shared MOVE verification for quarantine and recovery operations."""
from __future__ import annotations

from typing import Any

from ..identity import (
    IDENTITY_HEADER_FETCH,
    FULL_MESSAGE_PEEK,
)
from ..utils import chunks
from ..constants import BODY_FETCH_BATCH, PER_ID_SEARCH_THRESHOLD, IMAP_SEARCH_ALL
from ._helpers import verification_key_from_fields
from .report import VerificationKey

__all__ = ["verify_move_operations"]


def _build_header_search_criteria(expected: set[VerificationKey]) -> list[list[str]]:
    criteria_list: list[list[str]] = []
    for key in expected:
        if key.message_id:
            criteria_list.append(['HEADER', 'MESSAGE-ID', key.message_id])
    return criteria_list


def verify_move_operations(
    client: Any,
    target_folder: str,
    expected: set[VerificationKey],
    *,
    batch_size: int = BODY_FETCH_BATCH,
) -> int:
    """Verify that expected messages exist in the target folder after a MOVE.

    Searches the target folder by known message identities and only fetches
    messages that match, rather than scanning every message in the folder.
    Falls back to full-folder scan only when no usable search criteria exist.

    Args:
        client: IMAP client with target folder selected or selectable
        target_folder: Target folder name to verify
        expected: Set of VerificationKey tuples
        batch_size: Batch size for FETCH operations

    Returns:
        Number of verified messages

    Raises:
        RuntimeError: If any expected messages are not found in target folder
    """
    if not expected:
        return 0
    client.select_folder(target_folder, readonly=True)
    header_criteria = _build_header_search_criteria(expected)
    candidate_uids: set[int] = set()
    if header_criteria and len(header_criteria) <= PER_ID_SEARCH_THRESHOLD:
        for criteria in header_criteria:
            found = client.search(criteria)
            candidate_uids.update(int(uid) for uid in found)
    if not candidate_uids or len(header_criteria) < len(expected):
        candidate_uids = set(int(uid) for uid in client.search([IMAP_SEARCH_ALL]))
    sorted_uids = sorted(candidate_uids)
    observed: set[VerificationKey] = set()
    for batch in chunks(sorted_uids, batch_size):
        records = client.fetch(batch, [IDENTITY_HEADER_FETCH, FULL_MESSAGE_PEEK])
        for uid in batch:
            fields = records.get(uid)
            if fields is None:
                raise RuntimeError(f"Cannot read {target_folder!r} UID {uid}")
            key = verification_key_from_fields(target_folder, fields)
            if key is not None:
                observed.add(key)
    missing = expected - observed
    if missing:
        raise RuntimeError(
            f"MOVE acknowledged but {len(missing)} message(s) "
            f"were not verified (not independently visible) in {target_folder!r}. Do not retry blindly."
        )
    return len(observed & expected)
