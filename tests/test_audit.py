from __future__ import annotations

from dataclasses import asdict

from fakes import make_settings, make_source_mailbox, make_target_mailbox
from mail_migrator.ledger import CopyLedger
from mail_migrator.audit import audit_mailboxes, AuditResult


def _settings():
    return make_settings()


def _source():
    return make_source_mailbox(["INBOX"])


def _target():
    return make_target_mailbox()


def test_audit_empty_mailbox(tmp_path):
    cfg = _settings()
    ledger = CopyLedger(tmp_path / "journal.sqlite")
    try:
        src = _source()
        dst = _target()
        result = audit_mailboxes(cfg, ledger, src, dst)
        assert isinstance(result, AuditResult)
        assert result.scanned == 0
        assert result.verified == 0
        assert result.missing == 0
        assert result.unverifiable == 0
        assert result.complete
    finally:
        ledger.close()


def test_audit_result_complete_property():
    result = AuditResult()
    assert result.complete
    result.missing = 1
    assert not result.complete


def test_audit_result_as_dict():
    result = AuditResult(scanned=5, verified=3, missing=1, unverifiable=1)
    data = asdict(result)
    assert data["scanned"] == 5
    assert data["verified"] == 3
    assert data["missing"] == 1
    assert data["unverifiable"] == 1
