from __future__ import annotations

from fakes import make_settings
from mail_migrator.config import MailboxSettings, Settings
from mail_migrator.locking import migration_lock


def _settings():
    return make_settings()


def test_lock_creates_file(tmp_path):
    cfg = _settings()
    with migration_lock(cfg, directory=tmp_path) as path:
        assert path.exists()
        assert path.suffix == ".lock"
        assert path.parent == tmp_path


def test_lock_is_reentrant_for_same_process():
    cfg = _settings()
    with migration_lock(cfg):
        pass
    with migration_lock(cfg):
        pass


def test_lock_file_name_is_deterministic(tmp_path):
    cfg = _settings()
    with migration_lock(cfg, directory=tmp_path) as first:
        name1 = first.name
    with migration_lock(cfg, directory=tmp_path) as second:
        name2 = second.name
    assert name1 == name2


def test_lock_different_mailbox_pairs_get_different_files(tmp_path):
    cfg_a = _settings()
    src_b = MailboxSettings(
        email="other@example.org", provider="standard",
        host="imap.other.org", port=993, auth="password",
    )
    dst_b = MailboxSettings(
        email="new@example.org", provider="standard",
        host="imap.dest.test", port=993, auth="password",
    )
    cfg_b = Settings(source=src_b, destination=dst_b)
    with migration_lock(cfg_a, directory=tmp_path) as path_a:
        with migration_lock(cfg_b, directory=tmp_path) as path_b:
            assert path_a.name != path_b.name
