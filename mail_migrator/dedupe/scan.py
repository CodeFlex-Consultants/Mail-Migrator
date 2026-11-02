"""Read-only duplicate scanning logic."""
from __future__ import annotations

from typing import Any

from ..folders import extract_delimiter, normalise_flag, open_source_folder
from ..identity import (
    FULL_MESSAGE_PEEK,
    IDENTITY_HEADER_FETCH,
    extract_response_bytes,
    message_payload_digest,
    message_signature_relaxed,
)
from ..utils import chunks
from ..constants import (
    HEADER_FETCH_BATCH, BODY_FETCH_BATCH, IMAP_FETCH_FLAGS,
    IMAP_FLAG_NOSELECT, IMAP_FLAG_TRASH, IMAP_FLAG_JUNK, IMAP_FLAG_DRAFTS,
    IMAP_FLAG_ALL, IMAP_FLAG_DELETED, IMAP_FLAG_DRAFT,
)
from ..types import Provider
from .report import DuplicateGroup, DuplicateReport, is_quarantine_folder
from ._helpers import extract_flags

__all__ = ["scan_destination"]

_EXCLUDED_FLAGS = {IMAP_FLAG_NOSELECT, IMAP_FLAG_TRASH, IMAP_FLAG_JUNK, IMAP_FLAG_DRAFTS}


def _eligible_folders(client: Any, provider: str) -> tuple[list[str], list[str], str]:
    advertised = client.list_folders()
    separator = extract_delimiter(advertised)
    scan: list[str] = []
    skipped: list[str] = []
    if provider == Provider.GMAIL:
        from ..folders import source_is_gmail_all_mail
        all_mail = [name for flags, _sep, name in advertised if source_is_gmail_all_mail(name, flags)]
        if all_mail:
            return all_mail[:1], [name for _flags, _sep, name in advertised if name not in all_mail[:1]], separator

    from ..folders import SOURCE_TRASH_NAMES, SOURCE_FOLDER_ROLES
    excluded_names = SOURCE_TRASH_NAMES | {name for name, role in SOURCE_FOLDER_ROLES.items() if role in ("drafts", "junk")}
    for flags, _sep, name in advertised:
        special = {normalise_flag(flag).lower() for flag in flags}
        if (special & _EXCLUDED_FLAGS
                or IMAP_FLAG_ALL in special
                or name.casefold() in excluded_names
                or is_quarantine_folder(name, separator)):
            skipped.append(name)
        else:
            scan.append(name)
    return scan, skipped, separator




def _group_for_review(
    folder: str,
    validity: int | None,
    members: list[tuple[int, tuple[bytes, ...], tuple[str, str, str, str]]],
    reason: str,
) -> DuplicateGroup:
    ordered = sorted(members, key=lambda item: item[0])
    uid, flags, metadata = ordered[0]
    return DuplicateGroup(
        folder=folder, uidvalidity=validity, keeper_uid=uid,
        duplicate_uids=[member_uid for member_uid, _flags, _identity in ordered[1:]],
        message_id=metadata[0], sender=metadata[1], date=metadata[2],
        subject=metadata[3], mime_digest="",
        flags=[f.decode("ascii", "replace") for f in flags],
        eligible=False, reason=reason, match_method="review-only",
        member_signatures={member_uid: identity for member_uid, _f, identity in ordered},
    )


def scan_destination(client: Any, *, email: str, host: str, provider: str) -> DuplicateReport:
    """Read-only duplicate scan, including mail with changed/missing Message-IDs.

    Fetch message bodies only for exact sender/date/subject header candidates.
    Same-day lookalikes with differing times are reported for manual review only.
    Never infer duplicate content from a subject or a preview snippet.
    """
    report = DuplicateReport(destination=email, destination_host=host)
    folders, report.skipped_folders, _delimiter = _eligible_folders(client, provider)
    for folder in folders:
        validity, uids = open_source_folder(client, folder)
        uids = sorted(int(uid) for uid in uids)
        report.folders_scanned += 1
        report.messages_scanned += len(uids)
        print(f"[Dedupe] Scanning {folder!r}: {len(uids):,} messages", flush=True)

        exact_groups: dict[
            tuple[str, str, str],
            list[tuple[int, tuple[bytes, ...], tuple[str, str, str, str]]]
        ] = {}
        day_groups: dict[
            tuple[str, str, str],
            list[tuple[int, tuple[bytes, ...], tuple[str, str, str, str]]]
        ] = {}
        for batch in chunks(uids, HEADER_FETCH_BATCH):
            records = client.fetch(batch, [IDENTITY_HEADER_FETCH, IMAP_FETCH_FLAGS])
            for uid in batch:
                data = records.get(uid)
                if data is None:
                    report.unindexable_messages += 1
                    continue
                metadata = message_signature_relaxed(extract_response_bytes(data, header_only=True))
                if metadata is None:
                    report.unindexable_messages += 1
                    continue
                member = (uid, extract_flags(data), metadata)
                exact_groups.setdefault(metadata[1:], []).append(member)
                day_groups.setdefault((metadata[1], metadata[2][:10], metadata[3]), []).append(member)

        candidate_uids = {
            uid for members in exact_groups.values() if len(members) > 1
            for uid, _flags_value, _metadata in members
        }
        day_candidates = [
            (uid, flags, metadata)
            for _day_key, members in day_groups.items()
            if len(members) > 1
            for uid, flags, metadata in members
        ]
        review_candidates = [(uid, flags, metadata) for uid, flags, metadata in day_candidates
                             if uid not in candidate_uids]
        review_uids = {uid for uid, _f, _m in review_candidates}
        all_candidate_uids = candidate_uids | review_uids
        mime_digests: dict[int, bytes] = {}
        for batch in chunks(sorted(all_candidate_uids), BODY_FETCH_BATCH):
            records = client.fetch(batch, [FULL_MESSAGE_PEEK])
            for uid in batch:
                data = records.get(uid)
                if data is None:
                    raise RuntimeError(f"Missing message content for {folder!r} UID {uid}")
                mime_digests[uid] = message_payload_digest(extract_response_bytes(data, header_only=False))

        for _header_key, members in exact_groups.items():
            if len(members) < 2:
                continue
            by_digest: dict[bytes, list[tuple[int, tuple[bytes, ...], tuple[str, str, str, str]]]] = {}
            for uid, flags, metadata in members:
                by_digest.setdefault(mime_digests[uid], []).append((uid, flags, metadata))
            confirmed = False
            for digest, matches in by_digest.items():
                if len(matches) < 2:
                    continue
                confirmed = True
                matches.sort(key=lambda entry: entry[0])
                keeper_uid, keeper_flags, keeper_metadata = matches[0]
                consistent_flags = all(flags == keeper_flags for _, flags, _ in matches)
                deleted_or_draft = bool(set(keeper_flags) & {IMAP_FLAG_DELETED, IMAP_FLAG_DRAFT.lower()})
                eligible = (consistent_flags
                            and provider != Provider.GMAIL and not deleted_or_draft)
                reason = ("" if eligible else
                          "Gmail label model: report-only" if provider == Provider.GMAIL else
                          "Message flags differ: review manually" if not consistent_flags else
                          "Deletion/draft flags present: review manually")
                transport_ids = {metadata[0] for _, _, metadata in matches}
                method = "message-id-and-content" if len(transport_ids) == 1 and all(transport_ids) else "content-and-headers"
                report.groups.append(DuplicateGroup(
                    folder=folder, uidvalidity=validity,
                    keeper_uid=keeper_uid,
                    duplicate_uids=[uid for uid, _flags_value, _metadata in matches[1:]],
                    message_id=keeper_metadata[0], sender=keeper_metadata[1],
                    date=keeper_metadata[2], subject=keeper_metadata[3],
                    mime_digest=digest.hex(),
                    flags=[flag.decode("ascii", "replace") for flag in keeper_flags],
                    eligible=eligible, reason=reason, match_method=method,
                    member_signatures={uid: metadata for uid, _flags_value, metadata in matches},
                ))
            if not confirmed:
                report.review_groups.append(_group_for_review(
                    folder, validity, members,
                    "Same sender, exact timestamp and subject, but MIME content differs. Review manually."
                ))

        if review_candidates:
            by_day_digest: dict[bytes, list[tuple[int, tuple[bytes, ...], tuple[str, str, str, str]]]] = {}
            candidate_lookup = {uid: (flags, metadata) for uid, flags, metadata in review_candidates}
            for uid in review_uids:
                flags, metadata = candidate_lookup[uid]
                by_day_digest.setdefault(mime_digests[uid], []).append(
                    (uid, flags, metadata)
                )
            for _digest, matches in by_day_digest.items():
                if len(matches) < 2:
                    continue
                report.review_groups.append(_group_for_review(
                    folder, validity, matches,
                    "Same sender, date and subject, but different timestamps. Review manually."
                ))

    return report
