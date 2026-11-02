"""Regression cases from live mailbox lookalikes missed by v3.0.5."""
from __future__ import annotations

import json

from fakes import mail
from test_destination_dedupe import DestinationMailbox, _put, _scan
from mail_migrator.dedupe import QUARANTINE_ROOT, quarantine_duplicates, save_duplicate_report, inspect_quarantine


def replace_id(raw: bytes, new_id: bytes) -> bytes:
    return raw.replace(b'Message-ID: <same@example.test>', b'Message-ID: <' + new_id + b'>')


def test_different_message_ids_same_payload_detected_and_quarantined(tmp_path):
    client = DestinationMailbox()
    client.allow_move = True
    original = mail('same')
    _put(client, 'INBOX', 101, original)
    _put(client, 'INBOX', 102, replace_id(original, b'forwarded@relay.example'))
    report = _scan(client)
    assert report.candidates == 1
    assert report.eligible_candidates == 1
    assert report.groups[0].match_method == 'content-and-headers'
    quarantine_duplicates(client, report, provider='outlook')
    assert report.verified_quarantined == 1
    assert set(client.messages['INBOX']) == {101}
    save_duplicate_report(report, tmp_path)
    assert inspect_quarantine(client)


def test_missing_message_id_does_not_hide_identical_content():
    client = DestinationMailbox()
    original = mail('same').replace(b'Message-ID: <same@example.test>\r\n', b'')
    _put(client, 'INBOX', 101, original)
    _put(client, 'INBOX', 102, original)
    report = _scan(client)
    assert report.candidates == 1
    assert report.groups[0].match_method == 'content-and-headers'


def test_matching_sender_date_subject_but_different_body_is_review_only(tmp_path):
    client = DestinationMailbox()
    _put(client, 'INBOX', 101, mail('same', 'Bill A'))
    _put(client, 'INBOX', 102, mail('same', 'Bill B'))
    report = _scan(client)
    assert report.candidates == 0
    assert report.review_candidates == 1
    assert report.review_groups[0].eligible is False
    json_path, csv_path = save_duplicate_report(report, tmp_path)
    assert json.loads(json_path.read_text())['review_candidates'] == 1
    assert 'review-only' in csv_path.read_text(encoding='utf-8-sig')


def test_same_day_different_instant_review_only():
    client = DestinationMailbox()
    raw = mail('same')
    _put(client, 'INBOX', 101, raw)
    _put(client, 'INBOX', 102, raw.replace(b'08:00:00', b'09:00:00'))
    report = _scan(client)
    assert report.candidates == 0
    assert report.review_candidates == 1
    assert 'different timestamps' in report.review_groups[0].reason


def test_different_subject_is_never_auto_quarantined():
    client = DestinationMailbox()
    raw = mail('same')
    _put(client, 'INBOX', 101, raw)
    _put(client, 'INBOX', 102, raw.replace(b'Subject: Message same', b'Subject: Another notice'))
    assert _scan(client).candidates == 0


def test_same_content_with_mismatched_flags_cannot_be_quarantined():
    client = DestinationMailbox()
    raw = mail('same')
    _put(client, 'INBOX', 101, raw, (b'\\Seen',))
    _put(client, 'INBOX', 102, replace_id(raw, b'different@host'), ())
    report = _scan(client)
    assert report.candidates == 1
    assert report.eligible_candidates == 0
    assert 'flags differ' in report.groups[0].reason


def test_dedupe_never_scans_recovery_folder():
    client = DestinationMailbox()
    client.create_folder(f'{QUARANTINE_ROOT}/INBOX')
    raw = mail('same')
    _put(client, f'{QUARANTINE_ROOT}/INBOX', 101, raw)
    _put(client, f'{QUARANTINE_ROOT}/INBOX', 102, raw)
    assert _scan(client).candidates == 0
