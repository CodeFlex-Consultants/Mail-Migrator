from __future__ import annotations

import json
import logging

from mail_migrator.reporting import MigrationReport, configure_file_logging


def test_report_finish_and_save(tmp_path):
    report = MigrationReport(source="old@test.com", destination="new@test.com")
    report.uploaded = 42
    report.finish("completed")
    json_path, csv_path = report.save(tmp_path)
    assert json_path.exists()
    assert csv_path.exists()
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["uploaded"] == 42
    assert data["status"] == "completed"
    assert data["source"] == "old@test.com"
    assert data["destination"] == "new@test.com"
    assert data["finished_at"] is not None


def test_report_default_status_incomplete(tmp_path):
    report = MigrationReport(source="a@b.com", destination="c@d.com")
    json_path, _ = report.save(tmp_path)
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["status"] == "incomplete"
    assert data["finished_at"] is None


def test_report_csv_contains_folder_rows(tmp_path):
    report = MigrationReport(source="a@b.com", destination="c@d.com")
    report.folders = {
        "INBOX": {"scanned": 10, "verified": 8, "missing": 1, "unverifiable": 1},
        "Sent": {"scanned": 5, "verified": 5, "missing": 0, "unverifiable": 0},
    }
    _, csv_path = report.save(tmp_path)
    lines = csv_path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "folder,scanned,verified,missing,unverifiable"
    assert len(lines) == 3


def test_report_warnings_serialised(tmp_path):
    report = MigrationReport(source="a@b.com", destination="c@d.com")
    report.warnings = ["warning one", "warning two"]
    json_path, _ = report.save(tmp_path)
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["warnings"] == ["warning one", "warning two"]


def test_configure_file_logging_creates_logger(tmp_path):
    logger = configure_file_logging(tmp_path)
    assert logger.name == "mail_migrator"
    assert logger.level == logging.INFO
    assert not logger.propagate
    assert len(logger.handlers) >= 1


def test_configure_file_logging_writes_to_file(tmp_path):
    logger = configure_file_logging(tmp_path)
    logger.info("test message")
    for handler in logger.handlers:
        handler.flush()
    log_file = tmp_path / "migration.log"
    assert log_file.exists()
    content = log_file.read_text(encoding="utf-8")
    assert "test message" in content
