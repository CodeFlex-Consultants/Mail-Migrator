# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-11-01

Initial release of Mail Migrator, a provider-aware IMAP-to-IMAP mailbox
migration CLI with durable journalling, remote verification and resumability.

### Added

- **Migration engine** — copy-only, folder-based transfer coordinator with
  verified upload journal, incremental re-scan until quiet, adaptive batch
  sizing and bounded parallel uploads. Ambiguous APPEND outcomes are never
  retried blindly; they are reconciled against destination content.
- **Identity and deduplication** — transport-stable signature (Message-ID,
  From, Date, decoded Subject) plus decoded-MIME payload digest, with exact
  raw-byte fallback where headers are insufficient. Destination indexing
  loads identity headers in batched FETCHes and resolves duplicate candidates
  with size-filtered, lazy exact matching.
- **SQLite ledger** — WAL-mode journal with destination binding on first run,
  transfer state machine (UPLOADING → ACKNOWLEDGED → VERIFIED), atomic Gmail
  ID/copy records, write-ahead source-move intents, legacy-config
  compatibility and LRU-cached Gmail ID lookups with chunked queries.
- **Gmail destination support** — label-aware import using All Mail as the
  physical store, X-GM-MSGID reconciliation, batched label application and
  per-message APPEND acknowledgement tracking.
- **Provider policies** — Outlook, Gmail, Virgin Media, Junara and standard
  IMAP profiles, including special-use folder roles and safe folder mapping.
- **Remote audit and repair** — `--verify` compares every source message with
  remote destination content; `--repair-missing` invalidates journalled copies
  only after the destination is proven absent; reconciliation pass resolves
  interrupted or unverified upload states without revisiting verified history.
- **Destination duplicate inventory** — independent read-only scanner with
  parallel worker sessions, review-only reporting for ambiguous matches,
  opt-in quarantine with pre-MOVE UIDVALIDITY/content verification, and
  recovery of legacy quarantine folders to visible top-level folders.
- **Source cleanup** — opt-in, verified UID MOVE to Trash per message with
  double-fetch content confirmation and durable move intents; never EXPUNGE.
- **EML backup** — source-only, resumable RFC822 export with per-folder
  manifests, hash-suffixed folder names and batched fsync.
- **Preflight** — automatic read-only account, folder and disk-space checks
  before any transfer; never creates remote folders implicitly.
- **Safety** — OS-level mailbox-pair lock across processes, Windows Credential
  Manager / OS keyring secret storage, OAuth token caching (Microsoft MSAL,
  Google auth), owner-restricted files, CSV formula-injection escaping and
  credential-free logging.
- **CLI** — mutually exclusive operation modes, preflight gating, live console
  progress sink, JSON/CSV reports, rotating progress log and defined exit
  codes (0 success, 1 fatal, 2 warnings, 3 incomplete, 130 interrupted).
- **Tooling** — `run.ps1` / `run.sh` wrappers, example configurations for
  common mailbox pairs, GitHub Actions CI (Windows + Ubuntu, Python 3.15/3.16)
  with syntax check, pytest coverage gate (70%) and ruff static checks.
- **Test suite** — 180 tests with in-memory IMAP fakes covering migration
  core, engine policies, dedupe, quarantine verification, parallel dedupe,
  legacy identity handling, transport recovery, locking, credentials, backup,
  reporting and CLI handlers (81% line coverage).

### Performance notes

Implementation characteristics baked into this release: batched upload
verification (single payload pass per batch), lazily computed raw digests,
size-filtered exact-match scans, chunked SQL `IN` clauses, bounded
pending-future windows for parallel uploads, and 500-per-FETCH initial
destination indexing. Gmail destinations upload sequentially by design:
Gmail does not advertise MULTIAPPEND and the no-blind-retry protocol requires
per-message acknowledgement tracking.

### Known constraints

- IMAP only: no contacts, calendars, Outlook rules or provider settings.
- Source deletion is MOVE-to-Trash only; providers handle expiration.
- Gmail draft state is not preserved; Gmail sources cannot be cleaned up.
- Destination endpoint changes after first run are refused (journal binding).

