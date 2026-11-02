"""Per-run JSON/CSV summaries and structured logs without email content."""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass, field
from datetime import datetime, UTC
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re

import sys

from .utils import open_private_file, restrict_file_to_owner, sanitize_csv_field, mkdir_private


class _SecureRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        stream = super()._open()
        base = Path(self.baseFilename)
        if sys.platform == 'win32':
            restrict_file_to_owner(base)
        else:
            try:
                os.chmod(base, 0o600)
            except OSError:
                pass
        return stream


class SensitiveDataFilter(logging.Filter):
    """Redact sensitive patterns from log records for defense-in-depth."""

    _SENSITIVE_PATTERNS = (
        re.compile(r'\bBearer\s+[A-Za-z0-9._\-]+', re.IGNORECASE),
        re.compile(r'(password|passwd|pwd|secret|token|api_key|apikey|authorization)\s*[=:]\s*\S+', re.IGNORECASE),
        re.compile(r'-----BEGIN\s+[A-Z\s]*PRIVATE\s+KEY-----[\s\S]*?-----END\s+[A-Z\s]*PRIVATE\s+KEY-----'),
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: self._redact(v) if isinstance(v, str) else v for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(self._redact(a) if isinstance(a, str) else a for a in record.args)
        return True

    def _redact(self, value: str) -> str:
        for pattern in self._SENSITIVE_PATTERNS:
            value = pattern.sub('[REDACTED]', value)
        return value


@dataclass(slots=True)
class MigrationReport:
    status: str = 'incomplete'
    source: str = ''
    destination: str = ''
    started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    finished_at: str | None = None
    uploaded: int = 0
    previously_recorded: int = 0
    verified: int = 0
    missing: int = 0
    unverifiable: int = 0
    source_moved_to_trash: int = 0
    warnings: list[str] = field(default_factory=list)
    folders: dict[str, dict[str, int]] = field(default_factory=dict)

    @classmethod
    def from_audit(cls, audit_result: object, *, source: str, destination: str, status: str) -> MigrationReport:
        report = cls(source=source, destination=destination)
        report.verified = audit_result.verified
        report.missing = audit_result.missing
        report.unverifiable = audit_result.unverifiable
        report.folders = audit_result.per_folder
        report.finish(status)
        return report

    def finish(self, status: str) -> None:
        self.status = status
        self.finished_at = datetime.now(UTC).isoformat()

    def save(self, directory: Path) -> tuple[Path, Path]:
        mkdir_private(directory, parents=True, exist_ok=True)
        timestamp = self.started_at.replace(':', '-').replace('+', '_')
        suffix = f"-{os.getpid()}"
        json_path = directory / f'migration-{timestamp}{suffix}.json'
        csv_path = directory / f'migration-{timestamp}{suffix}.csv'
        fd = open_private_file(json_path, 'w')
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            output.write(json.dumps(asdict(self), indent=2, sort_keys=True))
        fd = open_private_file(csv_path, 'w')
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as output:
            writer = csv.DictWriter(output, fieldnames=['folder', 'scanned', 'verified', 'missing', 'unverifiable'])
            writer.writeheader()
            for folder, values in sorted(self.folders.items()):
                writer.writerow({'folder': sanitize_csv_field(folder), **values})
        return json_path, csv_path


def configure_file_logging(directory: Path) -> logging.Logger:
    mkdir_private(directory, parents=True, exist_ok=True)
    logger = logging.getLogger('mail_migrator')
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    log_path = directory / 'migration.log'
    handler = _SecureRotatingFileHandler(log_path, maxBytes=2_000_000,
                                         backupCount=5, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    handler.addFilter(SensitiveDataFilter())
    logger.addHandler(handler)
    logger.addFilter(SensitiveDataFilter())
    return logger
