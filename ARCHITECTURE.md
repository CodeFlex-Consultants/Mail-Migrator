# Architecture

- `config.py`: validated immutable mailbox/profile schema and legacy config parsing.
- `auth.py`, `credentials.py`: separate OAuth providers and Windows protected secrets.
- `imap.py`: TLS IMAP sessions, reconnecting read-only destination operations,
  independent per-thread upload sessions and bounded adaptive parallelism.
- `providers.py`, `folders.py`: provider policies, IMAP special-use roles, safe folder setup.
- `gmail_destination.py`: Gmail label-aware import with All Mail as physical store,
  X-GM-MSGID-based reconciliation and label STORE.
- `engine.py`: folder-based transfer coordinator, verified upload journal and legacy
  archive rehoming; upload requests are not blindly retried after ambiguity.
- `identity.py`: transport-stable identity plus decoded-MIME comparison, with
  exact raw message fallback where headers are insufficient.
- `ledger.py`: WAL SQLite history, compatibility migration, destination binding,
  atomic Gmail-ID/copy records, write-ahead move intents and transfer state.
- `audit.py`: remote identity/content verification, targeted recovery of uncertain
  uploads and explicit journal invalidation only after a target copy was proven absent.
- `execution.py`: mutually exclusive CLI modes, transfer strategy selection,
  bounded quiet-pass synchronisation and adaptive message-batch sizing.
- `preflight.py`: automatic read-only account/folder/disk preconditions; never
  creates remote folders or claims destination write permission without an upload.
- `source_cleanup.py`: opt-in, verified source UID MOVE to Trash; never EXPUNGE.
- `backup.py`: source-only resumable RFC822/EML export with per-folder manifest.
- `locking.py`: OS-level mailbox-pair lock across processes within a user profile.
- `reporting.py`: machine-readable reports, rotating progress log.
- `cli.py`: argument validation, preflight, progress, batch sync, exit semantics.

## Authentication and token storage

`auth.py` implements three authentication mechanisms: password-based (IMAP LOGIN),
Microsoft OAuth (device code flow), and Google OAuth (installed app flow). Each
mechanism uses platform-specific secure storage for credentials and tokens.

**Password authentication** uses the system credential store via `keyring`
(Windows Credential Manager, macOS Keychain, or Linux libsecret). Passwords are
never stored in plaintext files. If the credential store is unavailable, the user
is prompted interactively; the password is not persisted.

**Microsoft OAuth** uses MSAL with DPAPI-encrypted token cache on Windows,
Keychain on macOS, and libsecret on Linux. The token cache is stored in
`%LOCALAPPDATA%/MailMigrator/msal/` (Windows) or `~/.local/share/mail-migrator/msal/`
(Unix). Each account gets a separate encrypted cache file keyed by client ID and
email hash. The cache contains refresh tokens and is protected by OS-level
encryption.

**Google OAuth** uses the system credential store for token storage. If the
credential store rejects the token (e.g., size limit exceeded), the token falls
back to a DPAPI-encrypted file in `%LOCALAPPDATA%/MailMigrator/tokens/` (Windows)
or `~/.local/share/mail-migrator/tokens/` (Unix). The encrypted file uses
platform-specific encryption (DPAPI on Windows, Keychain on macOS, libsecret on
Linux) and is created with atomic write semantics (temp file + rename) to prevent
partial writes. Legacy plaintext JSON tokens are automatically migrated to
encrypted format on first use.

All token storage mechanisms verify that encryption is enabled before writing.
The code refuses to persist unencrypted tokens and raises `AuthenticationError`
if the platform's encryption backend is unavailable.

## Transfer and failure protocol

1. Acquire lock; validate profile and destination binding in the journal.
2. Authenticate source/destination, optionally back up source, and run automatic
   read-only folder and local-space preflight checks.
3. Reconcile previously uncertain uploads against destination content, then discover source folders. Apply provider policy; map destination folders.
4. Open source read-only; query source UIDVALIDITY and UIDs. Skip verified journal
   entries only for the current source UIDVALIDITY; `--verify` can reconcile them.
5. Before upload, compare existing destination headers and MIME payloads, including
   already-forwarded mail. On uncertain outcome, do not retry APPEND blindly.
6. Persist `uploading` and then `acknowledged` states. Read back from the remote
   destination and persist `verified` for proved content matches.
7. Repeat incremental scans until one finds no new uploads (at least two scans),
   bounded to five; warn if not quiet at the limit. Save JSON and CSV outcome.
8. Optional cleanup is an independent verification pass: for each source UID,
   recheck destination content, source UIDVALIDITY and raw source identity,
   write a MOVE intent, then UID MOVE only that source message to Trash.

The destination is not transactional with the source. Application-level guarantees
rely on durable intent logging, idempotent discovery, independent read-back and
explicit handling of ambiguous acknowledgements. Provider throttling and changes
outside this tool can still require operator reconciliation.

### Live progress

`mail_migrator.progress.ConsoleProgress` is a read-only progress sink, called by
the transfer, Gmail, audit, EML backup and cleanup modules after each confirmed
batch. It never writes authentication material or changes transfer decisions.
The CLI enables it unconditionally for normal runs; it also prints journal
states at the beginning and end of a run. A batch that fails before verification
is not counted as complete.

## Independent destination duplicate inventory

Destination quarantine runs through bounded independent worker IMAP
sessions; each worker caches its own selected folder, checks UIDVALIDITY when
switching folders and verifies keeper/candidate identity immediately before
MOVE. A coordinator controls scheduling and serialises report mutation. Uncertain
MOVE outcomes stop new work and are never retried blindly. Default concurrency
starts at three and ramps to ten; `--parallel N` overrides the maximum.

`mail_migrator.dedupe` is deliberately separate from migration history and
source connections. It performs an IMAP read-only header scan per physical
folder and fetches bodies only for potential identity collisions. Matching
requires normalized transport identity and decoded MIME payload. It preserves
folder boundaries and distinct flags. The opt-in quarantine path validates
UIDVALIDITY and server content again before each IMAP MOVE. Reports contain
candidate UIDs and the decisions taken; MOVE failures are fail-closed and not
blindly retried. Gmail exposes a read-only All Mail scan, avoiding confusion
between physical messages and multiple labels.

## Destination quarantine verification

Quarantine preflight verifies exact `LIST`/`SELECT` target folders and captures their UIDVALIDITY and UID sets before any MOVE. Parallel workers maintain independent selected-folder sessions. After acknowledged MOVEs, the coordinator compares new destination UIDs against expected message identities and MIME payload digests. Historical reports can be inspected read-only but may not contain destination UIDs. A failed verification leaves acknowledgements marked separately; no MOVE is retried.

## Historical duplicate matching

The read-only destination deduper builds header groups by sender address, exact
normalized Date (UTC), and decoded Subject, intentionally not requiring a
transport Message-ID. For matching header groups, it hashes decoded MIME parts
and attachment metadata. Equal content yields a confirmed group; unequal content
is reported as review-only. Same sender/subject/calendar day but differing
precise timestamps is also review-only. Ineligible flags, lack of UIDVALIDITY,
and Gmail label-backed mailboxes prohibit automatic quarantine.

Each source UID retains its own parsed transport identity. Prior to MOVE, worker
connections re-fetch and compare that identity, flags and decoded MIME digest;
after MOVE, recovery-folder UIDs are compared against the original per-copy
identities. Only server-confirmed recovery matches count as verified. Previously
quarantined messages are excluded from subsequent inventory scans.

## Deliberate performance tradeoffs

- **Startup destination indexing is blocking.** `ExistingMailboxIndex` loads
  identity headers for every existing destination message before the first
  upload. Deferred or background indexing would let the transfer loop run
  against an incomplete index and risk duplicate uploads, so the load stays
  synchronous and batched (500 header fields per FETCH on initial load) to
  bound its cost. Parallelising it would require extra authenticated
  destination connections fighting per-account rate limits.
- **Gmail destinations upload sequentially.** Gmail's CAPABILITY does not
  include MULTIAPPEND, pipelining would decouple APPEND acknowledgements from
  their per-message outcomes (which the no-blind-retry protocol must track),
  and label operations are deliberately serialised on one session.
- **Source bodies are fetched before deduplication.** Duplicate detection
  compares the decoded-MIME payload digest, which only exists once the full
  message is fetched, so a header-first pass saves no fetches: every message
  needs its body either to upload or to prove it is already present. The
  journal filter removes previously-copied UIDs before any fetch occurs.
