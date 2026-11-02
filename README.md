# Mail Migrator 1.0.0 — CLI only

A Windows-first, provider-aware IMAP-to-IMAP mailbox migration tool with a durable
SQLite journal, destination-side verification, resumability and explicit recovery.
**No desktop UI or installer is required.** The PowerShell launcher sets up a local
Python virtual environment. The default is **copy-only**; it never modifies source
mail unless source cleanup is explicitly requested and authorised.

## Requirements

- Windows 10/11, PowerShell 5.1+, Python **3.15+** with the `py` launcher.
- Source and destination mailboxes that permit IMAP access (some providers restrict it).
- Microsoft personal mailboxes: an existing **public-client** app registration that
  supports personal Microsoft accounts, plus its client ID in `microsoft_app.json`.
  The same registration may be reused across family accounts with separate consent.
- Gmail: eligible app password or desktop Google OAuth credentials. An OAuth application
  registration may be necessary depending on the Google account's policy.

### First run

1. Extract the ZIP to a local folder, not a shared network drive.
2. Copy `config.example.json` to `config.json` and edit the addresses/hosts.
   Alternatively generate a fresh example: `./run.ps1 --init-config ./profiles/mum.json`.
3. Copy `microsoft_app.example.json` to `microsoft_app.json` and insert the existing
   Microsoft app client ID when Outlook OAuth is required.
4. Run a small non-destructive trial, then the full migration:

```powershell
.\run.ps1 --limit 10
.\run.ps1
```

The normal command automatically checks account access and folder mappings,
chooses the destination-supported upload strategy, adapts fetch batch sizes,
repeats incremental scans until a quiet pass (up to five), verifies each newly
uploaded message on the remote destination, and reports progress. Full historical
verification remains available with `--verify` when needed.

No `--progress`, `--check-connections` or password-save flag is needed. Password-authenticated
mailboxes are cached per Windows user in **Windows Credential Manager** after a valid
login, and rejected cached passwords are automatically replaced after a fresh prompt.
Microsoft and Google OAuth sessions use separate token caches.

## Supported accounts

| Provider | IMAP host | Authentication | Import and export |
|---|---|---|---|
| Outlook.com / Hotmail | `outlook.office365.com` | Microsoft OAuth2 | Yes |
| Gmail | `imap.gmail.com` | Google OAuth2 or eligible app password | Yes |
| Virgin Media / NTLworld | `imap.virginmedia.com` | Email app password | Yes |
| Junara | `imap.junara.com` | Mailbox/app password | Yes |
| Standard IMAP | Configurable | Password authentication | Yes |

**Gmail destinations:** a Gmail-specific path imports a single physical message into
All Mail, then applies all corresponding labels using `X-GM-LABELS`. This path runs
serially because IMAP SELECT and label STORE share connection state. For Gmail
sources, `X-GM-MSGID` suppresses redundant copies of All Mail messages and IDs are
stored as text to support the complete unsigned 64-bit range. Gmail Drafts are
preserved as **Imported Drafts** rather than pretending an EML upload can re-create
Gmail's native editable draft state. Gmail's special-use Sent/Inbox labels are
applied through Gmail IMAP extensions; server permissions must allow the operation.
Gmail source deletion remains disabled because of overlapping labels.

**Non-Gmail destinations:** existing special folders (Inbox, Sent Items, Archive)
are used, with user folder hierarchies retained. Imported Trash/Junk become ordinary
retention-safe folders. Duplicate detection compares message identity and decoded
MIME content, including attachments, and falls back to exact bytes for messages
without usable Message-IDs. Forwarded messages with unchanged MIME are recognised.

## Commands

```powershell
# Ordinary migration: automatic preflight, adaptive transfers, verification,
# catch-up scans and live progress
.\run.ps1

# Only run preflight, without copying messages (optional diagnostic)
.\run.ps1 --preflight

# Preview source folder mappings and message counts
.\run.ps1 --dry-run

# Trial: 10 new messages, preserving source
.\run.ps1 --limit 10

# Force a fixed concurrency level for troubleshooting
.\run.ps1 --parallel 5 --no-multiappend

# Inspect previously quarantined messages
.\run.ps1 --inspect-quarantine

# Scan only the destination mailbox for existing duplicate messages;
# write a read-only JSON and CSV report; no old-mailbox login required
.\run.ps1 --dedupe-destination

# After reviewing the report, move same-folder duplicates into a recovery
# folder (retaining one original of each identical set)
.\run.ps1 --dedupe-destination --quarantine-duplicates `
  --confirm-destination-email new@outlook.com

# Independently read both mailboxes and audit all source messages
.\run.ps1 --verify

# Plan and re-upload journalled copies proved missing from destination
.\run.ps1 --repair-missing

# Export raw EML locally (use a trusted encrypted drive)
.\run.ps1 --backup-eml D:\MailBackup --backup-only

# Back up original EMLs, migrate fully, verify before moving source originals
.\run.ps1 --backup-eml D:\MailBackup --delete-after-copy `
  --confirm-source-email old@ntlworld.com

# Isolated family profiles
.\run.ps1 --config .\profiles\mum.json
.\run.ps1 --config .\profiles\dad.json --verify
```

### Destination-mailbox duplicate cleanup

This is **independent of migration history**, automatic forwarding, and the old
mailbox. It connects only to the configured **destination** IMAP account. Run a
read-only scan first:

```powershell
.\run.ps1 --dedupe-destination
# For another family profile:
.\run.ps1 --config .\profiles\mum.json --dedupe-destination
```

The command prints a per-folder count and writes `destination-dedupe-*.json`
and `.csv` reports to the usual report directory (normally `state/reports/`,
or `--report-dir`). These reports contain message subjects and sender addresses;
store them privately. No messages are moved, deleted or marked read.

The scanner checks **each ordinary folder independently**, reporting two
confidence levels:

- **Confirmed copies**: the sender's email address, exact UTC Date header,
  decoded Subject and decoded MIME payload (including attachments) match.
  A valid matching Message-ID is useful but **not mandatory**; an absent or
  rewritten Message-ID no longer hides an otherwise identical message.
  Only confirmed copies with matching IMAP flags and stable UIDVALIDITY are
  eligible for automatic quarantine. Outlook forwards that add relay headers
  remain detectable.
- **Lookalikes for manual review**: matching sender/subject/date with differing
  payloads, or matching sender/subject/UTC calendar day with different precise
  timestamps. These are written to JSON/CSV but **never** auto-quarantined.
  Subject similarities or preview text alone do not establish duplicate content.

The scan fetches full MIME bodies only for exact sender/date/subject candidates;
this keeps normal scans bounded for large mailboxes. The report also counts
messages that lack enough well-formed sender/date/subject headers to classify.
Those messages are not automatically quarantined.

After reviewing the report, explicitly opt into **quarantine**:

```powershell
.\run.ps1 --dedupe-destination --quarantine-duplicates `
  --confirm-destination-email new@outlook.com
```

Quarantine uses independent parallel IMAP sessions, starts with three workers,
and automatically scales up to ten. Use `--parallel 5` or `--parallel 10` with
this command for a fixed number of workers; the read-only scan remains serial.
It prints aggregate MOVE throughput and counts every ten acknowledged transfers.
The script now confirms that recovery folders appear in IMAP LIST and can be SELECTed **before** any MOVE, then re-reads the newly moved messages after the batch to confirm their exact message identities and MIME digests.
Some providers throttle concurrent connections; try `--parallel 3` if needed.

The tool scans again, checks `UIDVALIDITY` and re-fetches both the retained
message and extra copies immediately before each IMAP `MOVE` using a dedicated
connection per worker. Any failed/ambiguous MOVE stops scheduling more work;
already-running operations finish. Reports distinguish an acknowledged MOVE from an independently verified copy in the recovery folder. The CLI does not claim success until all acknowledgements are verified. A subsequent rescan is authoritative. It moves only
eligible extras into `Mail Migrator Duplicates/<original folder>`; one copy
remains in place. An ambiguous MOVE failure is **not** retried automatically.
The quarantine folder is excluded from subsequent duplicate scans.

**If an older version said it moved messages but you cannot see the folders**, do
not run quarantine again until you check where they went. Upgrade without
replacing `config.json`, `microsoft_app.json`, credentials or existing reports,
then run the **read-only destination-only** command:

```powershell
.\run.ps1 --inspect-quarantine
```

This reports the actual IMAP folder hierarchy, messages in each recovery folder,
and compares the latest earlier quarantine report with recoverable message
identities and full MIME digests. An exit code of `3` indicates missing content
or missing folders: stop cleanup and investigate. An exit code of `0` with a
matched report confirms that expected copies currently exist, but previous
releases didn't store destination UIDs, so an older specific MOVE cannot be
proven individually. If IMAP lists the folder but Outlook doesn't show it,
expand the parent and refresh/re-sign-in to Outlook.com. The inspection does
not connect to or change the old/source account.
Quarantined
messages remain recoverable, **but still count against mailbox storage**. Only
after reviewing them should you consider deleting the recovery folder manually.
The utility does not perform `EXPUNGE` or permanently delete these messages.

Safety rules: no cross-folder duplicate removal (messages in different folders
may be intentional); messages with different read/starred/answered flags or
marked Deleted/Draft are report-only. Drafts, Trash/Junk and quarantine folders
are excluded from ordinary scans. Gmail destination scanning uses only All Mail
and is **report-only**, because multiple Gmail labels refer to the same message.
IMAP servers that do not support `MOVE` cannot run quarantine. Destination
cleanup must not be run concurrently with other clients changing the same
folders. A second scan may be necessary after more forwarded mail arrives. Run the
read-only scan first and inspect the `match_method`, `reason` and `status`
columns of its CSV report. Never quarantine review-only groups. An Outlook
screenshot showing two similar subjects and dates is not proof of a duplicate;
the messages may have genuinely different bodies or attachments.

`--repair-missing` does **not** blindly trust the old journal: it checks remote
mail first, invalidates only proven missing copies, then reruns the migration.
Source deletion requires the exact source email argument and is prohibited with
`--limit`; only messages independently verified at the destination are MOVEd into
the source Trash. No unconditional `EXPUNGE` or permanent purge is implemented.
Trash auto-expiration is controlled by the email provider.

**Concurrent/multiple clients:** an OS-level per-mailbox lock refuses concurrent
migrations of the same account pair. Source UIDs are always checked with
`UIDVALIDITY`. A successful APPEND is distinguished from verified remote presence.
If an upload acknowledgement is lost, stop, recheck destination contents, and
resume; the utility does **not** blindly retry an ambiguous upload.

### What the tool does not guarantee

- A completely atomic migration across two independent mail services is impossible.
  Messages arriving after the final source scan need one more incremental run.
- A message a user moved from its mapped destination folder may be reported as
  missing, even if it is still somewhere else in the target mailbox.
- Providers can rewrite MIME, impose quota limits, reject label changes, or throttle
  connections. Failed/unverifiable copies remain recoverable; audit reports them.
- IMAP is for emails and IMAP folders/labels, not contacts, calendars, Outlook rules,
  or provider-specific signatures/settings. Native Gmail editable Draft state and
  conversation/thread IDs are not guaranteed to survive cross-account migration.
- EML backups are **unencrypted local files**; protect the drive accordingly.
- Tests use simulated mailboxes. Live Gmail/Outlook/Junara destructive
  workflows have **not** been independently certified; verify before source cleanup.

## Migration history and upgrade

`batch_size` is now the initial fetch size, adapted to observed payload size.
`--sync-passes` remains accepted as a hidden legacy maximum override, but is
not required for ordinary runs. The automatic ceiling is five passes. If new
messages are still being copied at the ceiling, the run reports a warning and
source deletion is blocked.

The SQLite ledger stores per-source UID, source UIDVALIDITY, destination folder,
upload state (`uploading`, `acknowledged`, `verified`), and destination UID where
available. Legacy `copied` and source move-intent tables remain intact. On first
run, the existing ledger is bound to the configured destination host/provider; later
changes to that endpoint are refused. **Verify your existing `config.json` before
upgrading.**

The default `config.json` uses `migration.sqlite`; extra profiles receive
independent journals under `state/`. The user's original cached Microsoft OAuth
and source app passwords are retained during upgrade.

### Live progress, reports and process outcomes

Progress is printed **automatically** during every normal migration; there is
no `--progress` switch. The console shows stages, previous journal status,
per-folder source counts and remaining messages, every batch with its
copy/deduplication counts, uploaded MiB and throughput, automatic incremental passes (until quiet, with a five-pass ceiling),
and a final transfer-state summary. Audits, EML backups and optional source
cleanup also show batch-level progress. This deliberately avoids one terminal
line per individual message and never treats an acknowledged-but-unverified
upload as complete. Percentages describe the messages discovered in the
current folder pass; arrivals after the final quiet scan still require another run.

Each run writes a timestamped JSON/CSV report and a bounded rotating diagnostic
log under `state/reports` (override via `--report-dir`). Email bodies/passwords
are never intentionally logged. Structured report statuses and exit codes:

| Exit code | Meaning |
|---|---|
| `0` | Completed or audit verified all messages |
| `1` | Fatal runtime error |
| `2` | Uploads completed but verification warnings remain |
| `3` | Incomplete verification, pending cleanup, or missing history |
| `130` | Interrupted by Ctrl+C |

Run `./run.ps1 --help` for all switches.

## Development (TDD and CI)

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python -m pip install -e '.[dev]'
.\.venv\Scripts\python -m pytest -q --cov=mail_migrator --cov-fail-under=70
.\.venv\Scripts\python -m compileall -q mail_migrator
```

GitHub Actions runs Windows/Linux tests on Python 3.15 and 3.16, checks syntax and
reports coverage. The CLI remains the only end-user interface; no installer is
provided. See `ARCHITECTURE.md`, `SECURITY.md`, and `CHANGELOG.md`.

## Outlook.com duplicate recovery folders (v1.0.0)

Outlook.com may expose `Mail Migrator Duplicates/Inbox` through IMAP LIST/SELECT
without displaying it as a nested folder in New Outlook. To avoid that mismatch,
**new quarantine destinations are top-level folders** named, for example,
`Mail Migrator Duplicates - Inbox` and `Mail Migrator Duplicates - Sent`.
Nested source folder names are flattened with a stable short suffix to avoid
path collisions.

Do **not** delete the old parent `Mail Migrator Duplicates` until all legacy
child paths have been inventoried as empty. IMAP confirmation cannot guarantee
instantaneous display in Outlook's UI: refresh Outlook.com/New Outlook afterward.
