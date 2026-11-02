"""Source deletion must be explicitly authorised, remote-verified, and recoverable."""
from __future__ import annotations

import json

import pytest

from fakes import Item, Mailbox, mail, make_settings, make_source_mailbox, make_target_mailbox
from mail_migrator.cli import make_parser, main
from mail_migrator.config import Settings
from mail_migrator.engine import migrate
from mail_migrator.ledger import CopyLedger
from mail_migrator.source_cleanup import cleanup_verified_source, preflight_source_cleanup
from mail_migrator.exceptions import ConfigurationError, FolderMappingError


def configured(*, provider="standard") -> Settings:
    return make_settings(
        source_email="old@example.org",
        source_provider=provider,
        source_host="imap.old.example",
        dest_email="new@example.net",
        dest_provider="standard",
        dest_host="imap.new.example",
        batch_size=2,
    )


def source():
    src = make_source_mailbox(["INBOX", "Projects/2026"])
    src.folders.append(((b"\\Trash",), b"/", "Deleted Items"))
    src.messages["Deleted Items"] = {}
    src.allow_move = True
    return src


def target():
    return make_target_mailbox([
        ((b"\\Inbox",), b"/", "INBOX"),
        ((b"\\Sent",), b"/", "Sent Items"),
        ((b"\\Drafts",), b"/", "Drafts"),
        ((b"\\Archive",), b"/", "Archive"),
    ])


def cleanup(settings, src, dst, ledger):
    trash = preflight_source_cleanup(settings, src)
    return cleanup_verified_source(settings, ledger, src, dst, trash_folder=trash)


def test_full_copy_then_verified_cleanup_preserves_destination_and_trashes_source(tmp_path):
    cfg, src, dst = configured(), source(), target()
    src.messages["INBOX"][5] = Item(mail("one"))
    src.messages["Projects/2026"][7] = Item(mail("two", "attachment contents"))
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        assert migrate(cfg, ledger, src, dst)[0] == 2
        result = cleanup(cfg, src, dst, ledger)
        assert result.moved_to_trash == 2
        assert result.unverified == result.not_recorded == 0
        assert not src.messages["INBOX"]
        assert not src.messages["Projects/2026"]
        assert len(src.messages["Deleted Items"]) == 2
        assert len(dst.messages["INBOX"]) == len(dst.messages["Projects/2026"]) == 1
        assert cleanup(cfg, src, dst, ledger).moved_to_trash == 0
        assert ledger.db.execute('SELECT COUNT(*) FROM source_trashed').fetchone()[0] == 2
        assert ledger.db.execute('SELECT COUNT(*) FROM copied').fetchone()[0] == 2
        assert src.source_readonly.count(False) == 2


def test_existing_forwarded_message_verifies_without_new_upload(tmp_path):
    cfg, src, dst = configured(), source(), target()
    raw = mail("forwarded")
    src.messages["INBOX"][7] = Item(raw)
    dst.messages["INBOX"][12] = Item(b"Received: relay\r\n" + raw)
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        assert migrate(cfg, ledger, src, dst)[0] == 0
        assert cleanup(cfg, src, dst, ledger).moved_to_trash == 1
        assert not dst.appended


def test_journal_entry_cannot_authorise_delete_without_remote_message(tmp_path):
    cfg, src, dst = configured(), source(), target()
    src.messages["INBOX"][1] = Item(mail("lost-from-destination"))
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        ledger.record(cfg, "INBOX", 321, 1, "INBOX")
        result = cleanup(cfg, src, dst, ledger)
        assert result.moved_to_trash == 0
        assert result.unverified == 1
        assert 1 in src.messages["INBOX"]


def test_unjournalled_source_never_moved_even_if_destination_has_duplicate(tmp_path):
    cfg, src, dst = configured(), source(), target()
    msg = mail("unjournalled")
    src.messages["INBOX"][1] = Item(msg)
    dst.messages["INBOX"][4] = Item(msg)
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        result = cleanup(cfg, src, dst, ledger)
        assert result.not_recorded == 1
        assert not src.moves


def test_missing_message_id_stays_in_source_after_copy(tmp_path):
    cfg, src, dst = configured(), source(), target()
    bad_headers = b"From: example@example.test\r\nSubject: No ID\r\n\r\nBody"
    src.messages["INBOX"][1] = Item(bad_headers)
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        assert migrate(cfg, ledger, src, dst)[0] == 1
        assert cleanup(cfg, src, dst, ledger).unverified == 1
        assert src.messages["INBOX"]


def test_changed_destination_body_blocks_deletion(tmp_path):
    cfg, src, dst = configured(), source(), target()
    src.messages["INBOX"][1] = Item(mail("id", "original"))
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        assert migrate(cfg, ledger, src, dst)[0] == 1
        dst.messages["INBOX"][1] = Item(mail("id", "modified"))
        assert cleanup(cfg, src, dst, ledger).unverified == 1
        assert src.messages["INBOX"]


def test_non_move_server_fails_before_source_modification():
    src = source()
    src.allow_move = False
    with pytest.raises(ConfigurationError, match="does not advertise MOVE"):
        preflight_source_cleanup(configured(), src)
    assert not src.moves


def test_gmail_cleanup_fails_closed_with_labels():
    with pytest.raises(ConfigurationError, match="disabled for Gmail"):
        preflight_source_cleanup(configured(provider="gmail"), source())


def test_no_trash_fails_closed():
    src = Mailbox(is_source=True, folders=[((), b"/", "INBOX")])
    src.allow_move = True
    with pytest.raises(FolderMappingError, match="Trash"):
        preflight_source_cleanup(configured(), src)


def test_ambiguous_trash_fails_closed():
    src = source()
    src.folders.append(((b"\\Trash",), b"/", "Extra Trash"))
    with pytest.raises(FolderMappingError, match="More than one"):
        preflight_source_cleanup(configured(), src)


def test_move_failure_does_not_acknowledge_source_deletion(tmp_path):
    cfg, src, dst = configured(), source(), target()
    src.messages["INBOX"][1] = Item(mail("one"))
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        assert migrate(cfg, ledger, src, dst)[0] == 1
        src.fail_move = True
        with pytest.raises(ConnectionError):
            cleanup(cfg, src, dst, ledger)
        assert ledger.db.execute('SELECT COUNT(*) FROM source_trashed').fetchone()[0] == 0
        assert 1 in src.messages["INBOX"]
        src.fail_move = False
        assert cleanup(cfg, src, dst, ledger).moved_to_trash == 1


def test_cli_requires_explicit_confirmation_and_no_limit(tmp_path):
    config = tmp_path / "p.json"
    config.write_text(json.dumps({
        "source": {"email": "old@example.org", "provider": "standard", "host": "imap.old.example"},
        "destination": {"email": "new@example.org", "provider": "standard", "host": "imap.new.example"},
    }))
    with pytest.raises(SystemExit, match="2"):
        main(["--config", str(config), "--delete-after-copy"])
    with pytest.raises(SystemExit, match="2"):
        main(["--config", str(config), "--delete-after-copy", "--confirm-source-email", "old@example.org", "--limit", "10"])


def test_parser_help_explains_no_permanent_purge():
    help_text = make_parser().format_help()
    assert "--delete-after-copy" in help_text
    assert "no EXPUNGE" in help_text


def test_nested_folder_named_trash_is_not_sufficient():
    src = Mailbox(is_source=True, folders=[((), b"/", "INBOX"), ((), b"/", "Projects/Trash")])
    src.allow_move = True
    with pytest.raises(FolderMappingError, match="identify an existing source Trash"):
        preflight_source_cleanup(configured(), src)


def test_already_trashed_messages_are_not_processed_or_moved_again(tmp_path):
    cfg, src, dst = configured(), source(), target()
    src.messages["Deleted Items"][5] = Item(mail("already-deleted"))
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        assert cleanup(cfg, src, dst, ledger).moved_to_trash == 0
        assert not src.moves


def test_failed_full_copy_means_cleanup_must_not_be_invoked(tmp_path):
    cfg, src, dst = configured(), source(), target()
    src.messages["INBOX"][1] = Item(mail("test"))
    dst.fail_after_append = True
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        with pytest.raises(ConnectionResetError):
            migrate(cfg, ledger, src, dst)
        assert not src.moves


def test_explicit_source_mailbox_selected_again_before_move(tmp_path):
    cfg, src, dst = configured(), source(), target()
    src.messages["INBOX"][1] = Item(mail("source-recheck"))
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        migrate(cfg, ledger, src, dst)
        previous = len(src.source_readonly)
        cleanup(cfg, src, dst, ledger)
        assert src.source_readonly[previous:][:3] == [True, False, True]


def test_cli_integration_full_copy_cleanup_only_after_verified(monkeypatch, tmp_path):
    from mail_migrator import cli, cli_handlers
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({
        "source": {"email": "old@example.org", "provider": "standard", "host": "imap.old.example"},
        "destination": {"email": "new@example.net", "provider": "standard", "host": "imap.new.example"},
    }))
    src, dst = source(), target()
    src.messages["INBOX"][1] = Item(mail("via-cli"))
    monkeypatch.setattr(cli, "build_authenticator", lambda *args, **kwargs: object())
    monkeypatch.setattr(cli, "connect", lambda settings, auth, purpose: src if purpose == "SOURCE" else dst)
    monkeypatch.setattr(cli_handlers, "supports_multiappend", lambda *args: False)
    monkeypatch.setattr(cli_handlers, "ParallelUploader", lambda *args: None)
    # ReconnectingSession is a delegating wrapper and uses the target's logout().
    src.logout = lambda: None
    dst.logout = lambda: None
    assert main(["--config", str(cfg), "--ledger", str(tmp_path / "state.sqlite"),
                 "--delete-after-copy", "--confirm-source-email", "old@example.org",
                 "--parallel", "1"]) == 0
    assert len(src.moves) == 1
    assert len(dst.appended) == 1


def test_second_run_does_not_reimport_messages_moved_to_source_trash(tmp_path):
    cfg, src, dst = configured(), source(), target()
    src.messages["INBOX"][1] = Item(mail("moved-original"))
    src.messages["Deleted Items"][17] = Item(mail("preexisting-trash"))
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        assert migrate(cfg, ledger, src, dst)[0] == 2
        assert cleanup(cfg, src, dst, ledger).moved_to_trash == 1
        assert len(src.messages["Deleted Items"]) == 2
        assert migrate(cfg, ledger, src, dst)[0] == 0
        assert len(dst.messages["INBOX"]) == 1
        assert len(dst.messages["Imported Deleted Items"]) == 1
        assert len(ledger.known_source_trash_fingerprints(cfg)) == 1


def test_source_trash_duplicate_survives_changed_received_headers(tmp_path):
    cfg, src, dst = configured(), source(), target()
    original = mail("moved")
    src.messages["INBOX"][1] = Item(original)
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        migrate(cfg, ledger, src, dst)
        cleanup(cfg, src, dst, ledger)
        src.messages["Deleted Items"][1] = Item(b"Received: unrelated\r\n" + original)
        assert migrate(cfg, ledger, src, dst)[0] == 0
        assert not dst.messages["Imported Deleted Items"]


def test_ambiguous_source_move_does_not_reimport_from_trash(tmp_path):
    cfg, src, dst = configured(), source(), target()
    src.messages["INBOX"][1] = Item(mail("lost-move-ack"))
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        assert migrate(cfg, ledger, src, dst)[0] == 1
        src.fail_after_move = True
        with pytest.raises(ConnectionResetError, match="response was lost"):
            cleanup(cfg, src, dst, ledger)
        assert ledger.db.execute("SELECT COUNT(*) FROM source_trashed").fetchone()[0] == 0
        assert ledger.db.execute("SELECT COUNT(*) FROM source_move_intents").fetchone()[0] == 1
        assert migrate(cfg, ledger, src, dst)[0] == 0
        assert not dst.messages["Imported Deleted Items"]


def test_successful_move_clears_write_ahead_intent(tmp_path):
    cfg, src, dst = configured(), source(), target()
    src.messages["INBOX"][1] = Item(mail("ack"))
    with CopyLedger(tmp_path / "ledger.sqlite") as ledger:
        migrate(cfg, ledger, src, dst)
        cleanup(cfg, src, dst, ledger)
        assert ledger.db.execute("SELECT COUNT(*) FROM source_move_intents").fetchone()[0] == 0
        assert ledger.db.execute("SELECT COUNT(*) FROM source_trashed").fetchone()[0] == 1
