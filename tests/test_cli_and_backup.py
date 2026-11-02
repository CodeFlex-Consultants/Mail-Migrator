from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from fakes import Item, Mailbox, mail
from mail_migrator import cli
from mail_migrator.backup import backup_source
from mail_migrator.config import MailboxSettings, Settings
from mail_migrator.imap import ParallelUploader
from mail_migrator.exceptions import ConfigurationError


def account_settings():
    return Settings(
        source=MailboxSettings('old@example.org', 'standard', 'imap.old.test', 993, 'password'),
        destination=MailboxSettings('new@example.org', 'standard', 'imap.new.test', 993, 'password'),
    )


def test_eml_backup_repeatable_preserves_raw_content(tmp_path):
    settings = account_settings()
    src = Mailbox(is_source=True, folders=[((), b'/', 'Travel/2026')])
    raw = mail('booking', 'Includes an attachment-like text')
    src.messages['Travel/2026'][77] = Item(raw)
    first = backup_source(settings, src, tmp_path / 'backup')
    second = backup_source(settings, src, tmp_path / 'backup')
    assert (first.files_written, second.already_present) == (1, 1)
    exported = list((tmp_path / 'backup').rglob('*.eml'))
    assert len(exported) == 1 and exported[0].read_bytes() == raw
    manifest = json.loads((tmp_path / 'backup' / 'manifest.json').read_text())
    assert manifest['folders']['Travel/2026']['count'] == 1


def test_v3_configuration_template_is_generated_without_authentication(tmp_path):
    config = tmp_path / 'profiles' / 'mum.json'
    assert cli.main(['--init-config', str(config)]) == 0
    data = json.loads(config.read_text())
    assert data['schema_version'] == 1
    with pytest.raises(SystemExit):
        cli.main(['--init-config', str(config)])


def test_v3_configuration_version_rejects_unknown(tmp_path):
    from mail_migrator.config import Settings
    config = tmp_path / 'p.json'
    config.write_text(json.dumps({'schema_version': 99, 'source': {}, 'destination': {}}))
    with pytest.raises(ConfigurationError, match='schema version 99 is newer'):
        Settings.from_file(config)


def test_adaptive_uploader_respects_configured_bounds(monkeypatch):
    monkeypatch.setattr('mail_migrator.imap.connect', lambda *_a, **_kw: None)
    class Completed:
        def result(self):
            return None
    uploader = ParallelUploader(account_settings().destination, MagicMock(), 10, adaptive=True)
    try:
        assert uploader.active_workers == 3
        monkeypatch.setattr(uploader, 'submit', lambda *args, **kwargs: Completed())
        # replace wait, because the fake Future has no thread-executor internals
        monkeypatch.setattr('mail_migrator.imap.wait', lambda futures, **_kw: (set(futures), set()))
        jobs = [(uid, mail(str(uid)), (), None) for uid in range(6)]
        assert len(list(uploader.upload_batch('INBOX', jobs))) == 6
        assert 3 <= uploader.active_workers <= 10
    finally:
        uploader.close()


def test_cli_disallows_unconfirmed_cleanup(tmp_path):
    config = tmp_path / 'p.json'
    config.write_text(json.dumps({
        'source': {'provider': 'standard', 'email': 'old@example.org', 'host': 'imap.old.test'},
        'destination': {'provider': 'standard', 'email': 'new@example.org', 'host': 'imap.new.test'},
    }))
    with pytest.raises(SystemExit):
        cli.main(['--config', str(config), '--delete-after-copy', '--limit', '10'])


def test_cli_exposes_v3_features():
    help_text = cli.make_parser().format_help()
    for flag in ('--parallel', '--verify', '--repair-missing',
                 '--preflight', '--backup-eml', '--report-dir', '--init-config'):
        assert flag in help_text
    assert "--progress" not in help_text
