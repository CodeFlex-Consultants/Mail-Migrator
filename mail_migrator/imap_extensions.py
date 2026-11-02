"""RFC 10022 IMAP extensions (UIDBATCHES)."""
from __future__ import annotations

import re
from imapclient import IMAPClient

from .constants import UIDBATCHES_MIN_BATCH_SIZE
from .exceptions import ImapOperationError

_UIDBATCHES_RESPONSE_RE = re.compile(
    rb"\*\s+UIDBATCHES\s+\([^)]*\)\s+(.+)",
    re.IGNORECASE,
)

_UID_RANGE_RE = re.compile(rb"(\d+):(\d+)")


def uidbatches(
    client: IMAPClient,
    batch_size: int,
    *,
    batch_range: str | None = None,
) -> list[tuple[int, int]]:
    """Request UID ranges that partition the mailbox into batches.

    Args:
        client: IMAPClient instance (must have folder selected).
        batch_size: Messages per batch (minimum 500 per RFC 10022).
        batch_range: Optional range like ``"1:10"`` to limit which batches
            the server returns.

    Returns:
        List of ``(start_uid, end_uid)`` tuples in descending order.

    Raises:
        ValueError: If *batch_size* is below the RFC minimum.
        ImapOperationError: If the server returns an error or the response
            cannot be parsed.
    """
    if batch_size < UIDBATCHES_MIN_BATCH_SIZE:
        raise ValueError(
            f"batch_size must be >= {UIDBATCHES_MIN_BATCH_SIZE} (RFC 10022 minimum), got {batch_size}"
        )

    command = f"UIDBATCHES {batch_size}"
    if batch_range:
        if not re.match(r'^\d+:\d+$', batch_range):
            raise ValueError(f"Invalid batch_range format: {batch_range}")
        command += f" {batch_range}"

    status, data = client._conn.command(command)

    if status != b"OK":
        error_text = b" ".join(data).decode("ascii", errors="replace") if data else "unknown error"
        raise ImapOperationError(f"UIDBATCHES failed: {error_text}")

    return _parse_uidbatches_response(data)


def _parse_uidbatches_response(data: list[bytes | None]) -> list[tuple[int, int]]:
    """Parse the untagged UIDBATCHES response into ``(start, end)`` tuples."""
    ranges: list[tuple[int, int]] = []
    for item in data:
        if item is None:
            continue
        match = _UIDBATCHES_RESPONSE_RE.search(item)
        if match is None:
            continue
        range_text = match.group(1)
        for range_match in _UID_RANGE_RE.finditer(range_text):
            start = int(range_match.group(1))
            end = int(range_match.group(2))
            ranges.append((start, end))
    return ranges
