"""Conservative deduplication against destination messages and forwards."""
from __future__ import annotations
from collections import OrderedDict
from email import policy
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser, BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from datetime import UTC
import hashlib
import bisect
import heapq
from itertools import islice
import threading
import time
from typing import Any
from collections.abc import Callable, Iterable, Sequence
from imapclient import IMAPClient
from .folders import select_outlook_folder, supports_uidbatches
from .utils import chunks, lru_evict
from .constants import (
    HEADER_FETCH_BATCH, HEADER_INDEX_LOAD_BATCH, UPLOAD_VERIFY_BATCH,
    MAX_RAW_DIGEST_SCAN_WINDOW, INITIAL_INDEX_WINDOW, UIDBATCHES_DEFAULT_BATCH_SIZE,
    MAX_CANDIDATES_PER_SIGNATURE, MAX_SIZE_FETCH_LIMIT, IMAP_FETCH_RFC822_SIZE,
    IMAP_RESPONSE_RFC822_SIZE, IMAP_RESPONSE_RFC822, IMAP_RESPONSE_BODY, IMAP_SEARCH_ALL,
    PAYLOAD_DIGEST_CACHE_MAX, PAYLOAD_DIGEST_CACHE_SHARDS, PAYLOAD_CACHE_KEY_HEAD_SIZE,
    LARGE_INDEX_LOG_THRESHOLD, INDEX_REFRESH_MIN_INTERVAL,
    BYTE_ORDER_BIG, UID_SEARCH_BATCH,
)
from .exceptions import ImapOperationError
from .imap_extensions import uidbatches
from .types import IndexContext

IDENTITY_HEADER_FETCH = "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM DATE SUBJECT)]"
FULL_MESSAGE_PEEK = "BODY.PEEK[]"


def _partition_uids_by_ranges(
    uids: list[int],
    uid_ranges: list[tuple[int, int]],
) -> list[list[int]]:
    """Partition UIDs into batches according to server-provided UID ranges.

    Each range is ``(high_uid, low_uid)`` in descending order per RFC 10022.
    UIDs not covered by any range are collected into a final batch.
    """
    if not uids:
        return []
    
    sorted_uids = sorted(uids)
    batches: list[list[int]] = []
    assigned_indices: set[int] = set()
    
    for high, low in uid_ranges:
        range_min, range_max = sorted((high, low))
        start_idx = bisect.bisect_left(sorted_uids, range_min)
        end_idx = bisect.bisect_right(sorted_uids, range_max, start_idx)
        
        batch = [sorted_uids[i] for i in range(start_idx, end_idx) if i not in assigned_indices]
        if batch:
            batches.append(batch)
            assigned_indices.update(range(start_idx, end_idx))
    
    remaining = [sorted_uids[i] for i in range(len(sorted_uids)) if i not in assigned_indices]
    if remaining:
        batches.append(remaining)
    
    return batches


def extract_response_bytes(fields: dict[bytes, Any], *, header_only: bool) -> bytes:
    """Read an IMAP FETCH response without relying on server key ordering."""
    for key, value in fields.items():
        if not isinstance(key, bytes) or not isinstance(value, bytes):
            continue
        name = key.upper()
        if header_only and b"HEADER.FIELDS" in name and name.startswith(b"BODY["):
            return value
        if not header_only and name in (IMAP_RESPONSE_BODY, IMAP_RESPONSE_RFC822):
            return value
    expected = "header fields" if header_only else "message body"
    raise ImapOperationError(f"Destination IMAP did not return expected {expected} from FETCH")


def _iter_raw_messages(
    fetched: dict[int, Any], batch: list[int], folder: str, *, strict: bool,
) -> Iterable[tuple[int, bytes | None]]:
    """Yield (uid, raw_bytes) pairs from an IMAP FETCH response.

    In strict mode, raises on missing data. In lenient mode, yields (uid, None)
    for missing entries.
    """
    for uid in batch:
        record = fetched.get(uid)
        if record is None:
            if strict:
                raise ImapOperationError(f'Source message {folder}:{uid} vanished during operation; rerun')
            yield uid, None
            continue
        try:
            raw = extract_response_bytes(record, header_only=False)
        except ImapOperationError:
            if strict:
                raise ImapOperationError(f'Source did not return body for {folder}:{uid}') from None
            yield uid, None
            continue
        yield uid, raw


def fetch_raw_messages_strict(
    fetched: dict[int, Any], batch: list[int], folder: str,
) -> dict[int, bytes]:
    """Extract raw messages from IMAP FETCH response, raising on any missing data.
    
    Use when all messages must be present (e.g., during migration or audit).
    """
    return {uid: raw for uid, raw in _iter_raw_messages(fetched, batch, folder, strict=True) if raw is not None}


def fetch_raw_messages_lenient(
    fetched: dict[int, Any], batch: list[int], folder: str,
) -> tuple[dict[int, bytes], int]:
    """Extract raw messages from IMAP FETCH response, counting missing data.
    
    Use when some messages may have vanished (e.g., during dedupe scanning).
    Returns (raw_messages, unresolved_count).
    """
    raw_messages: dict[int, bytes] = {}
    unresolved = 0
    for uid, raw in _iter_raw_messages(fetched, batch, folder, strict=False):
        if raw is None:
            unresolved += 1
        else:
            raw_messages[uid] = raw
    return raw_messages, unresolved

def _decode_header_value(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except (UnicodeError, ValueError, LookupError):
        return value


def _extract_message_id(headers) -> str:
    """Extract Message-ID from headers (with angle brackets if present)."""
    message_ids = headers.get_all("Message-ID", [])
    if len(message_ids) != 1:
        return ""
    return str(message_ids[0]).strip()


_response_bytes = extract_response_bytes


def _parse_identity_headers(
    raw_headers_or_message: bytes,
    *,
    require_valid_message_id: bool,
) -> tuple[str, str, str, str] | None:
    """Shared header parsing for transport-stable identity.
    
    Extracts Message-ID, sender, date, and subject from message headers.
    If require_valid_message_id is True, returns None for missing/malformed Message-ID.
    If False, allows empty Message-ID for fallback matching.
    """
    headers = BytesHeaderParser(policy=policy.default).parsebytes(raw_headers_or_message)
    
    message_id_raw = _extract_message_id(headers)
    if require_valid_message_id:
        if not message_id_raw:
            return None
        if not (message_id_raw.startswith("<") and message_id_raw.endswith(">")):
            return None
        message_id = message_id_raw[1:-1].strip()
        if not message_id or any(char.isspace() for char in message_id):
            return None
    else:
        if message_id_raw.startswith("<") and message_id_raw.endswith(">"):
            message_id = message_id_raw[1:-1].strip()
        else:
            message_id = message_id_raw
    
    sender = parseaddr(str(headers.get("From", "")))[1].casefold()
    raw_date = str(headers.get("Date", "")).strip()
    if not sender or not raw_date:
        return None
    try:
        parsed_date = parsedate_to_datetime(raw_date)
        if parsed_date.tzinfo is None:
            return None
        date = parsed_date.astimezone(UTC).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None
    
    subject = " ".join(_decode_header_value(str(headers.get("Subject", ""))).split())
    return (message_id, sender, date, subject)


def message_signature(raw_headers_or_message: bytes) -> tuple[str, str, str, str] | None:
    """Conservative transport-stable identity; never dedupe based on subject alone.

    Missing / malformed identity fields are intentionally not deduplicated:
    keeping an extra copy is safer than silently dropping a distinct email.
    """
    return _parse_identity_headers(raw_headers_or_message, require_valid_message_id=True)


def message_signature_relaxed(raw_headers_or_message: bytes) -> tuple[str, str, str, str] | None:
    """Header identity with optional Message-ID for dedupe scanning.

    Message-ID is frequently absent/replaced on legacy imports. Fallback matching
    still requires the same exact UTC date, sender, decoded subject and decoded
    MIME payload. A subject/date match alone never authorises quarantine.
    """
    return _parse_identity_headers(raw_headers_or_message, require_valid_message_id=False)

_PAYLOAD_DIGEST_CACHE_SHARD_MAX = PAYLOAD_DIGEST_CACHE_MAX // PAYLOAD_DIGEST_CACHE_SHARDS
_PAYLOAD_DIGEST_CACHE_SHARDS_DATA: list[OrderedDict[tuple[int, int], bytes]] = [
    OrderedDict() for _ in range(PAYLOAD_DIGEST_CACHE_SHARDS)
]
_PAYLOAD_DIGEST_CACHE_LOCKS = [threading.Lock() for _ in range(PAYLOAD_DIGEST_CACHE_SHARDS)]

def _payload_cache_key(raw_message: bytes) -> tuple[int, int]:
    head = raw_message[:PAYLOAD_CACHE_KEY_HEAD_SIZE]
    tail = raw_message[-PAYLOAD_CACHE_KEY_HEAD_SIZE:] if len(raw_message) > PAYLOAD_CACHE_KEY_HEAD_SIZE else b""
    cache_hash = int.from_bytes(hashlib.blake2b(head + tail, digest_size=16).digest(), 'big')
    return (len(raw_message), cache_hash)

def _cache_shard_index(cache_key: tuple[int, int]) -> int:
    return abs(cache_key[1]) % PAYLOAD_DIGEST_CACHE_SHARDS

def message_payload_digest(raw_message: bytes) -> bytes:
    """Hash decoded MIME leaves (including attachments), ignoring relay headers.

    Forwarding typically adds Received/Authentication-Results headers while
    retaining Message-ID and MIME body; decoded-leaf hashing survives changes
    to transfer encodings such as base64 line-wrapping. Hashing leaf metadata
    prevents conflating different attachments that have identical bytes.
    """
    cache_key = _payload_cache_key(raw_message)
    shard = _cache_shard_index(cache_key)
    shard_data = _PAYLOAD_DIGEST_CACHE_SHARDS_DATA[shard]
    with _PAYLOAD_DIGEST_CACHE_LOCKS[shard]:
        cached = shard_data.get(cache_key)
        if cached is not None:
            shard_data.move_to_end(cache_key)
    if cached is not None:
        return cached
    # Python 3.13+ includes 76% memory reduction for email.parser (CPython #115512).
    # For messages with large attachments, peak memory is ~1.7x message size vs 7-9x in older versions.
    # If profiling shows memory pressure, consider streaming parsers (fast_mail_parser) or
    # computing digest incrementally during fetch rather than parsing full structure.
    message = BytesParser(policy=policy.default).parsebytes(raw_message)
    digest = hashlib.sha256()
    leaf_count = 0
    for part in message.walk():
        if part.is_multipart():
            continue
        leaf_count += 1
        content_type = part.get_content_type().casefold()
        name = part.get_filename() or ""
        disposition = part.get_content_disposition() or ""
        for field in (content_type, name, disposition):
            encoded = field.encode("utf-8", errors="surrogateescape")
            digest.update(len(encoded).to_bytes(8, BYTE_ORDER_BIG))
            digest.update(encoded)
        payload = part.get_payload(decode=True)
        if payload is None:
            unencoded = part.get_payload()
            payload = (unencoded if isinstance(unencoded, bytes) else str(unencoded).encode("utf-8"))
        if content_type.startswith("text/"):
            payload = payload.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        digest.update(len(payload).to_bytes(8, BYTE_ORDER_BIG))
        digest.update(payload)
    digest.update(leaf_count.to_bytes(8, BYTE_ORDER_BIG))
    result = digest.digest()
    with _PAYLOAD_DIGEST_CACHE_LOCKS[shard]:
        while len(shard_data) >= _PAYLOAD_DIGEST_CACHE_SHARD_MAX:
            shard_data.popitem(last=False)
        shard_data[cache_key] = result
    return result


def ensure_digest(raw: bytes, digest: bytes | None) -> bytes:
    """Return the provided digest, or compute it from raw bytes if None."""
    return digest if digest is not None else message_payload_digest(raw)


def compute_message_identity(fields: dict[bytes, Any]) -> tuple[tuple[str, str, str, str] | None, bytes]:
    """Extract (signature, digest) from IMAP FETCH response fields.

    Returns (None, digest) when identity headers are unparseable (e.g. missing
    Message-ID in relaxed mode), in which case the digest is still usable for
    payload comparison.
    """
    signature = message_signature_relaxed(extract_response_bytes(fields, header_only=True))
    digest = message_payload_digest(extract_response_bytes(fields, header_only=False))
    return signature, digest

def message_fingerprint(raw_message: bytes, payload_digest: bytes | None = None, *, precomputed_signature: tuple[str, str, str, str] | None = None) -> str | None:
    """Stable content identity used to recognise messages previously moved to Trash.

    Both original transport identity and MIME payload must be available. Relay
    headers can change without changing this fingerprint.
    """
    signature = precomputed_signature if precomputed_signature is not None else message_signature(raw_message)
    if signature is None:
        return None
    digest = hashlib.sha256()
    for field in signature:
        encoded = field.encode("utf-8", errors="surrogateescape")
        digest.update(len(encoded).to_bytes(8, BYTE_ORDER_BIG))
        digest.update(encoded)
    if payload_digest is None:
        payload_digest = message_payload_digest(raw_message)
    digest.update(payload_digest)
    return digest.hexdigest()


def compute_fingerprint(raw_message: bytes) -> tuple[tuple[str, str, str, str], bytes] | None:
    """Compute (signature, payload_digest) for identity-based matching.

    Returns None when the message has no parseable transport-stable identity.
    Shared by audit, source cleanup, and engine modules to prevent drift.
    """
    signature = message_signature(raw_message)
    if signature is None:
        return None
    return (signature, message_payload_digest(raw_message))


def get_or_cache_index(
    cached_indices: OrderedDict,
    folder: str,
    client: Any,
    max_size: int,
    *,
    index_context: IndexContext | None = None,
) -> ExistingMailboxIndex:
    """Get or create a cached ExistingMailboxIndex with LRU eviction.
    
    Shared helper to prevent duplication across audit, engine, and other modules.
    """
    if folder not in cached_indices:
        cached_indices[folder] = ExistingMailboxIndex(
            client, folder,
            index_context=index_context,
        )
        if len(cached_indices) > max_size:
            cached_indices.popitem(last=False)
    else:
        cached_indices.move_to_end(folder)
    return cached_indices[folder]


class ExistingMailboxIndex:
    """Per-folder destination deduplication with read-only, batched IMAP FETCH.

    Only messages that match both the transport-stable identity and entire
    decoded MIME payload are considered duplicates. Server contents are never
    deleted or marked read. The index is periodically refreshed for new forwards.
    
    Uses bounded caches to prevent unbounded memory growth on large mailboxes.
    Payloads and message_digests are evicted when they exceed MAX_INDEX_CACHE_SIZE.
    
    Supports lazy/incremental indexing: when a folder has more than INITIAL_INDEX_WINDOW
    messages, only the most recent messages are indexed on startup. Older messages are
    loaded on demand when a lookup misses (via _ensure_full_index).

    Uses IMAP UIDBATCHES (RFC 10022) for server-controlled batch partitioning when the
    server advertises support. Falls back to client-side ``chunks()`` batching otherwise.
    """

    def __init__(
        self,
        client: IMAPClient,
        folder: str,
        *,
        index_context: IndexContext | None = None,
    ) -> None:
        from .constants import MAX_INDEX_CACHE_SIZE
        self.client = client
        self.folder = folder
        self._index_store = index_context.store if index_context else None
        self._destination_host = index_context.destination_host if index_context else ""
        self._destination_email = index_context.destination_email if index_context else ""
        self._uidvalidity: int = 0
        self.by_signature: OrderedDict[tuple[str, str, str, str], set[int]] = OrderedDict()
        self._by_signature_max = MAX_INDEX_CACHE_SIZE
        self.payloads: dict[int, bytes] = {}
        self.known_signatures: OrderedDict[tuple[tuple[str, str, str, str], bytes], None] = OrderedDict()
        self._known_signatures_max = MAX_INDEX_CACHE_SIZE
        self._signature_counts: dict[tuple[str, str, str, str], int] = {}
        self.highest_uid = 0
        self.message_digests: dict[int, bytes] = {}
        self._digest_to_uid: dict[bytes, int] = {}
        self._unhashed_uid_set: set[int] = set()
        self._sorted_unhashed_uids: list[int] = []
        self._uid_to_sig: dict[int, tuple[str, str, str, str]] = {}
        self._payload_access_order: OrderedDict[int, None] = OrderedDict()
        self._digest_access_order: OrderedDict[int, None] = OrderedDict()
        self._sorted_uids_cache: dict[tuple[str, str, str, str], list[int]] = {}
        self._last_refresh_time: float = 0.0
        self._partial: bool = False
        # Sentinel value 0 means "no UIDs indexed yet" or "unknown minimum".
        # Updated incrementally during index construction to avoid O(n) min() scans.
        self._min_uid: int = 0
        self._full_index_lock: threading.Lock = threading.Lock()
        self._supports_uidbatches: bool = supports_uidbatches(client)
        self._load_index()

    def _load_index(self) -> None:
        select_outlook_folder(self.client, self.folder)
        folder_info = self.client.select_folder(self.folder, readonly=True)
        exists_count = folder_info.get(b'EXISTS', 0) if isinstance(folder_info, dict) else 0
        uidnext = folder_info.get(b'UIDNEXT', 0) if isinstance(folder_info, dict) else 0
        self._uidvalidity = folder_info.get(b'UIDVALIDITY', 0) if isinstance(folder_info, dict) else 0
        loaded_from_cache = False
        if (
            self._index_store is not None
            and self._destination_host
            and self._destination_email
            and self._uidvalidity
        ):
            cached = self._index_store.load(
                self._destination_host, self._destination_email, self.folder, self._uidvalidity,
            )
            if cached is not None:
                cached_highest, cached_sigs = cached
                for uid, sig in cached_sigs.items():
                    self.by_signature.setdefault(sig, set()).add(uid)
                    self.by_signature.move_to_end(sig)
                    self._signature_counts[sig] = self._signature_counts.get(sig, 0) + 1
                    self._uid_to_sig[uid] = sig
                self.highest_uid = cached_highest
                self._min_uid = min(cached_sigs.keys()) if cached_sigs else 0
                loaded_from_cache = True
                cached_uids = set(cached_sigs.keys())
                # Batch UID searches to avoid IMAP 1MB line limit on large mailboxes.
                # This increases round-trips but prevents search failures on mailboxes with 150K+ messages.
                all_indexed_uids_set: set[int] = set()
                for batch_start in range(1, self.highest_uid + 1, UID_SEARCH_BATCH):
                    batch_end = min(batch_start + UID_SEARCH_BATCH - 1, self.highest_uid)
                    all_indexed_uids_set.update(self.client.search(["UID", f"{batch_start}:{batch_end}"]))
                missing_uids = [uid for uid in all_indexed_uids_set if uid not in cached_uids]
                stale_uids = cached_uids - all_indexed_uids_set
                if stale_uids:
                    for uid in stale_uids:
                        sig = self._uid_to_sig.pop(uid, None)
                        if sig is not None:
                            self.by_signature[sig].discard(uid)
                            if not self.by_signature[sig]:
                                del self.by_signature[sig]
                                self._sorted_uids_cache.pop(sig, None)
                                self._signature_counts.pop(sig, None)
                    remaining_cached = cached_uids - stale_uids
                    self._min_uid = min(remaining_cached) if remaining_cached else 0
                unseen = list(self.client.search(["UID", f"{self.highest_uid + 1}:*"]))
                unseen = sorted(uid for uid in unseen if uid > self.highest_uid)
                if missing_uids:
                    self._unhashed_uid_set = set(missing_uids)
                    self._sorted_unhashed_uids = sorted(missing_uids)
                    self._add_headers(missing_uids, batch_size=HEADER_INDEX_LOAD_BATCH)
                    print(
                        f"  Re-indexed {len(missing_uids):,} evicted signatures",
                        flush=True,
                    )
                if unseen:
                    if missing_uids:
                        self._unhashed_uid_set.update(unseen)
                        self._sorted_unhashed_uids = list(heapq.merge(self._sorted_unhashed_uids, unseen))
                    else:
                        self._unhashed_uid_set = set(unseen)
                        self._sorted_unhashed_uids = list(unseen)
                    self._add_headers(unseen, batch_size=HEADER_INDEX_LOAD_BATCH)
                    self.highest_uid = max(unseen)
                print(
                    f"  Restored {len(cached_sigs):,} cached signatures, "
                    f"fetched {len(unseen):,} new messages",
                    flush=True,
                )
        if not loaded_from_cache:
            if exists_count > INITIAL_INDEX_WINDOW and uidnext > 1:
                window_start = max(1, uidnext - INITIAL_INDEX_WINDOW)
                initial_uids = list(self.client.search(["UID", f"{window_start}:*"]))
                self._partial = True
                older_count = exists_count - len(initial_uids)
                print(
                    f"  Partial index: {len(initial_uids):,} recent of {exists_count:,} messages "
                    f"({older_count:,} older messages deferred)",
                    flush=True,
                )
            else:
                initial_uids = list(self.client.search([IMAP_SEARCH_ALL]))
                if len(initial_uids) > LARGE_INDEX_LOG_THRESHOLD:
                    print(f"  Indexing {len(initial_uids):,} existing messages (this may take a minute)...", flush=True)
            self._unhashed_uid_set = set(initial_uids)
            self._sorted_unhashed_uids = sorted(initial_uids)
            uid_ranges = self._get_uid_batches()
            self._add_headers(initial_uids, batch_size=HEADER_INDEX_LOAD_BATCH, uid_ranges=uid_ranges)
            self.highest_uid = max(initial_uids, default=0)
            self._min_uid = min(initial_uids) if initial_uids else 0
            if not self._partial:
                print(f"  Checked {len(initial_uids)} existing destination messages for duplicates")

    @staticmethod
    def _touch_access_order(access_order: OrderedDict, key: object) -> None:
        if key in access_order:
            access_order.move_to_end(key)
        else:
            access_order[key] = None

    def _fetch_and_cache_payloads(
        self, uids: list[int], *, match_predicate: Callable[[int], bool] | None = None,
    ) -> int | None:
        """Fetch payloads for UIDs and cache them.

        If match_predicate is provided, returns the first UID that matches
        after completing the current batch. Stops fetching further batches
        once a match is found. Returns None if no match or no predicate.
        """
        matched_uid: int | None = None
        for batch in chunks(uids, UPLOAD_VERIFY_BATCH):
            fetched = self.client.fetch(batch, [FULL_MESSAGE_PEEK])
            for uid in batch:
                values = fetched.get(uid)
                if values is None:
                    self._raise_missing_uid(uid)
                self.payloads[uid] = message_payload_digest(
                    _response_bytes(values, header_only=False)
                )
                self._touch_access_order(self._payload_access_order, uid)
                if match_predicate is not None and matched_uid is None and match_predicate(uid):
                    matched_uid = uid
            if matched_uid is not None:
                break
        return matched_uid

    def _evict_payloads_if_needed(self) -> None:
        from .constants import MAX_INDEX_CACHE_SIZE
        lru_evict(self.payloads, self._payload_access_order, MAX_INDEX_CACHE_SIZE)
    
    def _evict_digests_if_needed(self) -> None:
        from .constants import MAX_INDEX_CACHE_SIZE
        def cleanup_digest(_uid: int, digest: bytes) -> None:
            self._digest_to_uid.pop(digest, None)
        lru_evict(self.message_digests, self._digest_access_order, MAX_INDEX_CACHE_SIZE, cleanup_digest)
    
    def _decrement_signature_count(self, sig: str) -> None:
        self._signature_counts[sig] -= 1
        if self._signature_counts[sig] == 0:
            del self._signature_counts[sig]
    
    def _evict_known_signatures_if_needed(self) -> None:
        def cleanup_signature(key: tuple[str, bytes], _value: set[int]) -> None:
            sig = key[0]
            self._decrement_signature_count(sig)
        lru_evict(self.known_signatures, self.known_signatures, self._known_signatures_max, cleanup_signature)

    def _evict_by_signature_if_needed(self) -> None:
        def cleanup_signature(sig: str, uids: set[int]) -> None:
            self._sorted_uids_cache.pop(sig, None)
            self._decrement_signature_count(sig)
            for uid in uids:
                self._uid_to_sig.pop(uid, None)
        lru_evict(self.by_signature, self.by_signature, self._by_signature_max, cleanup_signature)

    def _raise_missing_uid(self, uid: int) -> None:
        raise ImapOperationError(f"Destination did not return message UID {uid} in {self.folder}")

    def _ensure_full_index(self) -> None:
        if not self._partial:
            return
        with self._full_index_lock:
            if not self._partial:
                return
            all_indexed: set[int] = set()
            for uid_set in self.by_signature.values():
                all_indexed.update(uid_set)
            all_indexed.update(self._unhashed_uid_set)
            lowest_indexed = self._min_uid if self._min_uid > 0 else (min(all_indexed) if all_indexed else 1)
            if lowest_indexed <= 1:
                self._partial = False
                return
            older_uids = list(self.client.search(["UID", f"1:{lowest_indexed - 1}"]))
            remaining = [uid for uid in older_uids if uid not in all_indexed]
            if remaining:
                total = len(remaining)
                print(f"  Loading {total:,} older messages for full index...", flush=True)
                self._unhashed_uid_set.update(remaining)
                self._sorted_unhashed_uids = list(heapq.merge(self._sorted_unhashed_uids or [], remaining))
                uid_ranges = self._get_uid_batches()
                self._add_headers(remaining, batch_size=HEADER_INDEX_LOAD_BATCH, uid_ranges=uid_ranges)
                self._min_uid = min(remaining)
            self._partial = False
            print(f"  Full index loaded: {len(all_indexed) + len(remaining):,} total messages", flush=True)

    def _get_uid_batches(self, batch_size: int = UIDBATCHES_DEFAULT_BATCH_SIZE) -> list[tuple[int, int]] | None:
        """Get UID batches from server if UIDBATCHES is supported, else None."""
        if not self._supports_uidbatches:
            return None
        try:
            ranges = uidbatches(self.client, batch_size)
            if ranges:
                print(f"  Using UIDBATCHES: {len(ranges)} server-provided batches", flush=True)
            return ranges
        except (ImapOperationError, ValueError) as exc:
            print(f"  UIDBATCHES failed ({exc}), falling back to client-side batching", flush=True)
            self._supports_uidbatches = False
            return None

    def persist(self) -> None:
        """Save current index state to the persistent store if configured."""
        if self._partial:
            return
        if self._index_store is None or not self._destination_host or not self._destination_email:
            return
        if not self._uidvalidity:
            return
        signatures: dict[int, tuple[str, str, str, str]] = {}
        for sig, uids in self.by_signature.items():
            for uid in uids:
                signatures[uid] = sig
        if not signatures:
            return
        self._index_store.save(
            self._destination_host,
            self._destination_email,
            self.folder,
            self._uidvalidity,
            self.highest_uid,
            signatures,
        )

    def _add_headers(
        self,
        uids: list[int],
        *,
        batch_size: int = HEADER_FETCH_BATCH,
        uid_ranges: list[tuple[int, int]] | None = None,
    ) -> None:
        batches: Iterable[Sequence[int]]
        if uid_ranges:
            batches = _partition_uids_by_ranges(uids, uid_ranges)
        else:
            batches = chunks(uids, batch_size)
        for batch in batches:
            fetched = self.client.fetch(batch, [IDENTITY_HEADER_FETCH])
            for uid in batch:
                values = fetched.get(uid)
                if values is None:
                    raise ImapOperationError(f"Destination did not return header data for UID {uid} in {self.folder}")
                signature = message_signature(_response_bytes(values, header_only=True))
                if signature is not None:
                    if signature in self.by_signature:
                        self._sorted_uids_cache.pop(signature, None)
                    self.by_signature.setdefault(signature, set()).add(uid)
                    self._signature_counts[signature] = self._signature_counts.get(signature, 0) + 1
                    self.by_signature.move_to_end(signature)
                    self._uid_to_sig[uid] = signature
            self._evict_by_signature_if_needed()

    def refresh_new_messages(self, *, min_interval: float = INDEX_REFRESH_MIN_INTERVAL) -> None:
        """Pick up forwards that arrived after initial folder indexing.
        
        Args:
            min_interval: Minimum seconds between refreshes. If called more recently,
                         this is a no-op. Use 0.0 to force refresh.
        """
        now = time.monotonic()
        if min_interval > 0.0 and (now - self._last_refresh_time) < min_interval:
            return
        unseen = list(self.client.search(["UID", f"{self.highest_uid + 1}:*"]))
        unseen = sorted(uid for uid in unseen if uid > self.highest_uid)
        if unseen:
            self._unhashed_uid_set.update(unseen)
            self._sorted_unhashed_uids = list(heapq.merge(self._sorted_unhashed_uids, unseen))
            self._add_headers(unseen)
            self.highest_uid = max(unseen)
        self._last_refresh_time = now

    def matching_payloads(
        self,
        raw_source_messages: Iterable[bytes],
        precomputed_signatures: dict[bytes, tuple[str, str, str, str]] | None = None,
        max_candidates_per_signature: int = MAX_CANDIDATES_PER_SIGNATURE,
    ) -> dict[bytes, tuple[str, str, str, str]]:
        """Fetch bodies only when identity headers matched potential duplicates.
        
        Returns a mapping of message bytes to their computed signatures.
        
        Args:
            raw_source_messages: Raw message bytes to match
            precomputed_signatures: Optional mapping of message bytes to precomputed signatures
                                   to avoid redundant header parsing
            max_candidates_per_signature: Maximum number of candidate UIDs to fetch per signature.
                                         Limits body fetches for signatures with many matches (e.g., mailing lists).
        """
        signatures: dict[bytes, tuple[str, str, str, str]] = {}
        for message in raw_source_messages:
            if precomputed_signatures and message in precomputed_signatures:
                signature = precomputed_signatures[message]
            else:
                signature = message_signature(message)
            if signature is not None:
                signatures[message] = signature
        candidates = sorted({
            uid for signature in signatures.values()
            for uid in self.by_signature.get(signature, ()) if uid not in self.payloads
        })
        if len(candidates) > max_candidates_per_signature * len(signatures):
            candidates = candidates[:max_candidates_per_signature * len(signatures)]
        for signature in signatures.values():
            if signature in self.by_signature:
                self.by_signature.move_to_end(signature)
        if candidates:
            self._fetch_and_cache_payloads(candidates)
        self._evict_payloads_if_needed()
        return signatures

    def contains(self, signature: tuple[str, str, str, str], digest: bytes) -> bool:
        if (signature, digest) in self.known_signatures:
            self.known_signatures.move_to_end((signature, digest))
            return True
        if signature in self.by_signature:
            self.by_signature.move_to_end(signature)
        for uid in self.by_signature.get(signature, ()):
            if self.payloads.get(uid) == digest:
                self._touch_access_order(self._payload_access_order, uid)
                return True
        if self._partial:
            self._ensure_full_index()
        candidate_uids = list(islice(
            (uid for uid in self.by_signature.get(signature, ()) if uid not in self.payloads),
            MAX_CANDIDATES_PER_SIGNATURE,
        ))
        if candidate_uids:
            matched = self._fetch_and_cache_payloads(
                candidate_uids, match_predicate=lambda uid: self.payloads.get(uid) == digest,
            )
            self._evict_payloads_if_needed()
            if matched is not None:
                return True
        return False

    def has_signature(self, signature: tuple[str, str, str, str]) -> bool:
        """Check if signature exists in index without requiring digest.
        
        Use this to avoid expensive digest computation for messages with unique signatures.
        """
        if signature in self.by_signature:
            self.by_signature.move_to_end(signature)
            return True
        if signature in self._signature_counts:
            return True
        if self._partial:
            self._ensure_full_index()
            return signature in self.by_signature or signature in self._signature_counts
        return False

    def find_remote_uid(self, signature: tuple[str, str, str, str], digest: bytes) -> int | None:
        """Return a real IMAP UID only after matching the remote MIME payload."""
        if signature in self.by_signature:
            self.by_signature.move_to_end(signature)
            if signature not in self._sorted_uids_cache:
                self._sorted_uids_cache[signature] = sorted(self.by_signature[signature])
            result = next((uid for uid in self._sorted_uids_cache[signature]
                          if self.payloads.get(uid) == digest), None)
            if result is not None:
                return result
        if self._partial:
            self._ensure_full_index()
            if signature in self.by_signature:
                if signature not in self._sorted_uids_cache:
                    self._sorted_uids_cache[signature] = sorted(self.by_signature[signature])
                result = next((uid for uid in self._sorted_uids_cache[signature]
                              if self.payloads.get(uid) == digest), None)
                if result is not None:
                    return result
                candidate_uids = [uid for uid in self._sorted_uids_cache[signature] if uid not in self.payloads]
                if candidate_uids:
                    matched = self._fetch_and_cache_payloads(
                        candidate_uids, match_predicate=lambda uid: self.payloads.get(uid) == digest,
                    )
                    self._evict_payloads_if_needed()
                    if matched is not None:
                        return matched
        return None

    def contains_remote(self, signature: tuple[str, str, str, str], digest: bytes) -> bool:
        """For destructive cleanup, ignore optimistic local upload acknowledgements."""
        return self.find_remote_uid(signature, digest) is not None

    def contains_remote_with_refetch(self, signature: tuple[str, str, str, str], digest: bytes) -> bool:
        """Ensure full index coverage before checking for a remote match.
        
        When the index is partial (lazy-loaded), triggers a full index load to
        avoid false negatives for older messages. When already full, relies on
        the existing index state.
        """
        if self._partial:
            self._ensure_full_index()
        return self.find_remote_uid(signature, digest) is not None

    def _scan_unhashed_by_size(
        self, unhashed_uids: list[int], expected_sizes: set[int],
        *, match_predicate: Callable[[int, bytes], bool] | None = None,
    ) -> tuple[dict[int, bytes], int | None]:
        """Fetch sizes, filter by expected sizes, then hash matching bodies.

        Returns a tuple of (uid_to_digest mapping, matched_uid or None).
        If match_predicate is provided, returns the first UID that matches
        after completing the current batch. Stops fetching further batches
        once a match is found.
        """
        from hashlib import sha256
        size_uids: dict[int, list[int]] = {}
        for batch in chunks(unhashed_uids, UPLOAD_VERIFY_BATCH):
            size_data = self.client.fetch(batch, [IMAP_FETCH_RFC822_SIZE])
            for uid in batch:
                size_info = size_data.get(uid, {})
                msg_size = size_info.get(IMAP_RESPONSE_RFC822_SIZE)
                if msg_size is not None and int(msg_size) in expected_sizes:
                    size_uids.setdefault(int(msg_size), []).append(uid)
        result: dict[int, bytes] = {}
        all_candidates = [uid for candidates in size_uids.values() for uid in candidates]
        matched_uid: int | None = None
        for batch in chunks(all_candidates, UPLOAD_VERIFY_BATCH):
            fetched = self.client.fetch(batch, [FULL_MESSAGE_PEEK])
            for uid in batch:
                values = fetched.get(uid)
                if values is None:
                    self._raise_missing_uid(uid)
                digest = sha256(_response_bytes(values, header_only=False)).digest()
                self.message_digests[uid] = digest
                self._digest_to_uid[digest] = uid
                if uid in self._digest_access_order:
                    self._digest_access_order.move_to_end(uid)
                else:
                    self._digest_access_order[uid] = None
                result[uid] = digest
                if match_predicate is not None and matched_uid is None and match_predicate(uid, digest):
                    matched_uid = uid
            if matched_uid is not None:
                break
        return result, matched_uid

    def find_exact_raw(self, raw_message: bytes, *, max_scan: int | None = None) -> int | None:
        """Find exact raw match using size-based filtering to minimize body fetches.
        
        First filters by message size (RFC822.SIZE), then only fetches and hashes
        bodies that match the expected size. This dramatically reduces network traffic.
        
        Args:
            raw_message: The raw message bytes to find
            max_scan: Maximum number of unhashed UIDs to scan. None uses default.
        """
        from hashlib import sha256
        expected = sha256(raw_message).digest()
        expected_size = len(raw_message)
        uid = self._digest_to_uid.get(expected)
        if uid is not None:
            self._touch_access_order(self._digest_access_order, uid)
            return uid
        unhashed_uids = self._get_sorted_unhashed_uids()
        scan_limit = max_scan if max_scan is not None else MAX_RAW_DIGEST_SCAN_WINDOW
        if len(unhashed_uids) > scan_limit:
            unhashed_uids = unhashed_uids[-scan_limit:]
        max_size_fetch = min(len(unhashed_uids), MAX_SIZE_FETCH_LIMIT)
        unhashed_uids = unhashed_uids[-max_size_fetch:]
        uid_to_digest, matched_uid = self._scan_unhashed_by_size(
            unhashed_uids, {expected_size},
            match_predicate=lambda _uid, digest: digest == expected,
        )
        self._remove_from_unhashed(set(uid_to_digest.keys()))
        self._evict_digests_if_needed()
        return matched_uid

    def _remove_from_unhashed(self, uids: set[int]) -> None:
        if not uids:
            return
        self._unhashed_uid_set.difference_update(uids)
        write_pos = 0
        for read_pos in range(len(self._sorted_unhashed_uids)):
            uid = self._sorted_unhashed_uids[read_pos]
            if uid not in uids:
                self._sorted_unhashed_uids[write_pos] = uid
                write_pos += 1
        del self._sorted_unhashed_uids[write_pos:]
    
    def _get_sorted_unhashed_uids(self) -> list[int]:
        if not self._sorted_unhashed_uids and self._unhashed_uid_set:
            self._sorted_unhashed_uids = sorted(self._unhashed_uid_set)
        return self._sorted_unhashed_uids

    def find_best_match(
        self, raw_message: bytes, precomputed_digest: bytes | None = None, *,
        precomputed_signature: tuple[str, str, str, str] | None = None, refresh: bool = True,
        max_raw_scan: int | None = None
    ) -> int | None:
        """Try signature-based lookup first, fall back to exact raw match.

        Encapsulates the common pattern of attempting identity-based matching
        before falling back to exact byte comparison.

        Args:
            raw_message: The raw message bytes to find
            precomputed_digest: Optional precomputed payload digest to avoid recomputation
            precomputed_signature: Optional precomputed signature to avoid redundant header parsing
            refresh: Whether to refresh new messages from the server (default True).
                     Set to False when the caller has already refreshed to avoid
                     redundant IMAP SEARCH round-trips.
            max_raw_scan: Maximum number of unhashed UIDs to scan for exact raw match.
                          None uses the default MAX_RAW_DIGEST_SCAN_WINDOW.
        """
        if refresh:
            self.refresh_new_messages()
        signature = precomputed_signature if precomputed_signature is not None else message_signature(raw_message)
        if signature is None:
            return self.find_exact_raw(raw_message, max_scan=max_raw_scan)
        self.matching_payloads([raw_message], precomputed_signatures={raw_message: signature} if precomputed_signature is not None else None)
        digest = precomputed_digest if precomputed_digest is not None else message_payload_digest(raw_message)
        return self.find_remote_uid(signature, digest)
    
    def find_best_matches_batch(
        self, messages: list[tuple[int, bytes, bytes | None, tuple[str, str, str, str] | None]],
        *, refresh: bool = True, max_scan: int | None = None
    ) -> dict[int, int | None]:
        """Batch version of find_best_match for multiple messages.
        
        Processes all messages in a single batch operation to minimize network round-trips.
        
        Args:
            messages: List of (uid, raw_message, precomputed_digest, precomputed_signature) tuples
            refresh: Whether to refresh new messages from the server
            max_scan: Maximum number of unhashed UIDs to scan (None uses MAX_RAW_DIGEST_SCAN_WINDOW)
        
        Returns:
            Dictionary mapping source UIDs to destination UIDs (or None if not found)
        """
        if refresh:
            self.refresh_new_messages()
        raw_messages = [raw for _uid, raw, _digest, _sig in messages]
        precomputed_signatures = {raw: sig for _uid, raw, _digest, sig in messages if sig is not None}
        self.matching_payloads(raw_messages, precomputed_signatures=precomputed_signatures if precomputed_signatures else None)
        result: dict[int, int | None] = {}
        signatureless_messages: list[tuple[int, bytes]] = []
        for uid, raw, digest, signature in messages:
            if signature is None:
                signatureless_messages.append((uid, raw))
            else:
                effective_digest = ensure_digest(raw, digest)
                result[uid] = self.find_remote_uid(signature, effective_digest)
        if signatureless_messages:
            result.update(self._find_exact_raw_batch(signatureless_messages, max_scan=max_scan))
        return result

    def _find_exact_raw_batch(self, messages: list[tuple[int, bytes]], *, max_scan: int | None = None) -> dict[int, int | None]:
        """Batch exact raw matching for multiple messages without signatures.
        
        Collects all size fetches into one pass, then batches body fetches for
        size-matched candidates across all messages.
        
        Args:
            messages: List of (uid, raw_message) tuples
            max_scan: Maximum number of unhashed UIDs to scan (None uses MAX_RAW_DIGEST_SCAN_WINDOW)
        """
        from hashlib import sha256
        digest_cache = {uid: sha256(raw).digest() for uid, raw in messages}
        result: dict[int, int | None] = {}
        for uid, _raw in messages:
            expected = digest_cache[uid]
            cached_uid = self._digest_to_uid.get(expected)
            if cached_uid is not None:
                self._touch_access_order(self._digest_access_order, cached_uid)
                result[uid] = cached_uid
        remaining = [(uid, raw) for uid, raw in messages if uid not in result]
        if not remaining:
            return result
        all_expected = {digest_cache[uid]: len(raw) for uid, raw in remaining}
        unique_expected = {digest: size for digest, size in all_expected.items() if digest not in self._digest_to_uid}
        unhashed_uids = self._get_sorted_unhashed_uids()
        scan_limit = max_scan if max_scan is not None else MAX_RAW_DIGEST_SCAN_WINDOW
        if len(unhashed_uids) > scan_limit:
            unhashed_uids = unhashed_uids[-scan_limit:]
        max_size_fetch = min(len(unhashed_uids), MAX_SIZE_FETCH_LIMIT)
        unhashed_uids = unhashed_uids[-max_size_fetch:]
        needed_sizes = set(unique_expected.values())
        uid_to_digest, _matched_uid = self._scan_unhashed_by_size(unhashed_uids, needed_sizes)
        for uid, _raw in remaining:
            expected = digest_cache[uid]
            result[uid] = self._digest_to_uid.get(expected)
        self._remove_from_unhashed(set(uid_to_digest.keys()))
        self._evict_digests_if_needed()
        return result

    def note_uploaded(self, signature: tuple[str, str, str, str] | None, digest: bytes | None) -> None:
        if signature is not None and digest is not None:
            key = (signature, digest)
            if key in self.known_signatures:
                self.known_signatures.move_to_end(key)
            else:
                self.known_signatures[key] = None
                self._signature_counts[signature] = self._signature_counts.get(signature, 0) + 1
                self._evict_known_signatures_if_needed()

    def register_uploaded_uid(
        self,
        signature: tuple[str, str, str, str] | None,
        digest: bytes | None,
        destination_uid: int,
    ) -> None:
        """Register a destination UID from an APPEND response for immediate verification.
        
        When the APPEND response includes the destination UID (via UIDPLUS extension),
        register it directly in the index so verification can skip the SEARCH round-trip.
        """
        if signature is None or digest is None or destination_uid is None:
            return
        self.by_signature.setdefault(signature, set()).add(destination_uid)
        self.by_signature.move_to_end(signature)
        self._signature_counts[signature] = self._signature_counts.get(signature, 0) + 1
        self.payloads[destination_uid] = digest
        self._payload_access_order[destination_uid] = None
        self.message_digests[destination_uid] = digest
        self._digest_to_uid[digest] = destination_uid
        self._digest_access_order[destination_uid] = None
        if destination_uid > self.highest_uid:
            self.highest_uid = destination_uid
        key = (signature, digest)
        if key not in self.known_signatures:
            self.known_signatures[key] = None
            self._evict_known_signatures_if_needed()
        self._evict_by_signature_if_needed()
        self._evict_payloads_if_needed()
        self._evict_digests_if_needed()
    
    def prepare_for_batch(self, raw_source_messages: Iterable[bytes], *, refresh: bool | None = None) -> dict[bytes, tuple[str, str, str, str]]:
        """Prepare index for batch matching: refresh and fetch matching payloads.
        
        Encapsulates the common pattern of refreshing new messages and then
        fetching payloads for messages that match the batch identities.
        
        Args:
            raw_source_messages: Raw message bytes to match
            refresh: Whether to refresh new messages from the server.
                     If None (default), automatically decides based on last refresh time.
                     Set to False to force skip refresh, or True to force refresh.
        
        Returns a mapping of message bytes to their computed signatures.
        """
        if refresh is None:
            self.refresh_new_messages(min_interval=INDEX_REFRESH_MIN_INTERVAL)
        elif refresh:
            self.refresh_new_messages(min_interval=0.0)
        return self.matching_payloads(raw_source_messages)
