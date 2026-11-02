<!-- codeflex-engineering-standards:start -->
## ⛔ MANDATORY PRE-FLIGHT — TWO-STAGE SKILL LOADING (ALL MODES)

**This section applies to ALL execution modes: plan, code, explore, review, etc.**
**No exceptions. No mode-specific bypasses.**

The resolved Engineering Standards for this repository are mandatory. They may include CodeFlex baseline Skills and configured client/repository Skills. Approved client/repository standards supersede conflicting CodeFlex defaults where the resolved configuration says they do; rules marked non-overridable must not be bypassed automatically.

Canonical resolved Engineering Skills for this repository are stored under `.codeflex/skills/`.

### ⛔ STAGE 1 — BEFORE EXPLORATION (Cross-Cutting Skills)

**Load these BEFORE any file reading, searching, or exploration:**

1. **Check for global standards** — Check whether `~/.agents/AGENTS.md` exists (a global CodeFlex Engineering Standards file shared across all projects on this machine, with skills stored under `~/.agents/skills/`). If it exists, read it and load any cross-cutting skills it lists — these apply in addition to the skills below, regardless of harness. If it does not exist, skip this step.

2. **Load cross-cutting skills** — Invoke `skill` for each skill in the "ALWAYS LOAD (Cross-Cutting)" section below. These apply to every task regardless of technology.

3. **State what you loaded** — Before your first non-skill tool call, state explicitly in your response:

   > "Stage 1 skills loaded: <list>."

Cross-cutting skills are the **only** skills loaded before exploration. Technology-specific skills wait until Stage 2.

### ⛔ STAGE 2 — AFTER EXPLORATION, BEFORE DESIGN (Technology-Specific Skills)

**After Stage 1 exploration identifies technologies, load relevant skills BEFORE any design, planning, or implementation:**

1. **Identify technologies** — Based on exploration results, determine which technologies are involved (e.g., TypeScript, .NET, Angular, Vitest).

2. **Determine which skills apply** — Check if your harness supports scoped rule files (codeflex-scoped-*.md in the harness rules directory like .kilo/rules/, .claude/rules/, .cursor/rules/). If they exist, read them to determine which skills apply to the file paths you expect to touch. If not, use the technology-specific skills listed below directly based on the technologies identified.

3. **Load technology-specific skills** — Invoke `skill` for each skill (codeflex and client/repository) that applies to the identified technologies.

4. **State what you loaded** — Before any design or implementation work, state explicitly:

   > "Stage 2 skills loaded: <list>. Technologies detected: <list>."

**DO NOT** proceed to design, planning, or implementation until Stage 2 is complete. Exploration (reading files, searching, understanding the codebase) happens between Stage 1 and Stage 2.

### ⛔ SUBAGENT DELEGATION — HARD REQUIREMENT

**CRITICAL: Subagents do NOT inherit your loaded skills. You MUST include skill loading instructions in EVERY subagent prompt. This is not optional.**

**Before spawning ANY subagent, you MUST:**

**This applies to ALL sub-agents, including:**
- Review sub-agents (security, performance, business logic, deploy safety, duplication, dead code tracks)
- Explore sub-agents (read/search tasks)
- Implementation sub-agents (write code)
- Verification sub-agents (test/run commands)

1. Copy the skill loading block below into the subagent's prompt (verbatim, do not paraphrase)
2. Verify the skill loading block is present before calling the `task` tool
3. If the skill loading block is missing from your prompt, STOP and add it

**Skill loading block to include in EVERY subagent prompt:**

```
MANDATORY: Load these skills via the `skill` tool BEFORE any other work:
- codeflex-domain-driven-design
- codeflex-code-craftsmanship
- codeflex-context-engineering
- codeflex-documentation
- codeflex-fable-domain
- codeflex-fable-judge
- codeflex-fable-loop
- codeflex-fable-method
- codeflex-no-magic-strings
- codeflex-subagents


After loading skills, state: "Skills loaded: <list>. Technologies detected: <list>."
Do NOT proceed with your task until you have loaded these skills and stated what you loaded.
```

**Skill assignment by subagent type:**

| Subagent Type | Cross-Cutting Skills | Technology-Specific Skills |
|---------------|---------------------|---------------------------|
| Explore (read/search only) | YES (always) | YES (if task touches specific technologies) |
| Design/Plan | YES (always) | YES (always) |
| Implementation (write code) | YES (always) | YES (always) |
| Verification/Test | YES (always) | YES (always) |
| Review (security, performance, etc.) | YES (always) | YES (if applicable to the track) |

**Example: Review sub-agent prompt (COPY THIS STRUCTURE)**

```
Track: security
Diff scope: commit 6c4bab51f20e2d35cd8f5f705a30267b3a23fb36
Changed files: mail_migrator/auth.py, mail_migrator/credentials.py

MANDATORY: Load these skills via the `skill` tool BEFORE any other work:
- codeflex-domain-driven-design
- codeflex-code-craftsmanship
- codeflex-context-engineering
- codeflex-documentation
- codeflex-fable-domain
- codeflex-fable-judge
- codeflex-fable-loop
- codeflex-fable-method
- codeflex-no-magic-strings
- codeflex-subagents


After loading skills, state: "Skills loaded: <list>. Technologies detected: <list>."
Do NOT proceed with your task until you have loaded these skills and stated what you loaded.

Return only high-confidence findings with this exact shape:
- path
- line (changed line in the reviewed diff only)
- confidence (high only)
- why (1-2 short sentences)
- finding (short, clear, and specific)
- suggestion (one concise fix direction when useful)

If the track has no solid issue, return NO_FINDINGS.
```

**Example: Implementation subagent prompt (COPY THIS STRUCTURE)**

```
Objective: Add rate limiting to API endpoints

MANDATORY: Load these skills via the `skill` tool BEFORE any other work:
- codeflex-domain-driven-design
- codeflex-code-craftsmanship
- codeflex-context-engineering
- codeflex-documentation
- codeflex-fable-domain
- codeflex-fable-judge
- codeflex-fable-loop
- codeflex-fable-method
- codeflex-no-magic-strings
- codeflex-subagents
- *(No technology-specific skills resolved)*

After loading skills, state: "Skills loaded: <list>. Technologies detected: <list>."
Do NOT proceed with your task until you have loaded these skills and stated what you loaded.

Scope: src/Api/Controllers/
Expected output: Updated endpoints with rate limiting, tests passing
```

**VERIFICATION CHECKLIST BEFORE SPAWNING SUBAGENT:**
- [ ] I have included the skill loading block in the subagent prompt
- [ ] The skill loading block lists all cross-cutting skills
- [ ] The skill loading block includes technology-specific skills (if applicable)
- [ ] The skill loading block instructs the subagent to load skills BEFORE any other work
- [ ] The skill loading block instructs the subagent to state what it loaded
- [ ] For review sub-agents: the prompt specifies the track (security, performance, etc.) and diff scope

**If any checkbox is unchecked, DO NOT spawn the subagent. Add the missing content first.**

**Skipping skill loading in subagents is a process failure. The orchestrator is responsible for ensuring every subagent loads skills.**

### ⛔ HARNESS-SPECIFIC ANCHORING

**For harnesses with phased modes (e.g., Claude Code Plan Mode), anchor skill loading to harness-native checkpoints:**

- **Stage 1 skills** load before Phase 1 (Explore)
- **Stage 2 skills** load before Phase 2 (Design)
- Anchor to harness-native checkpoints, not generic "before any action"

This ensures skill loading complements harness workflows rather than conflicting with them.

### ⛔ VERIFICATION CHECKLIST (REQUIRED BEFORE PROCEEDING)

**Before making ANY tool call other than `skill`, verify ALL of the following:**

**Stage 1 (before exploration):**
- [ ] I have checked for `~/.agents/AGENTS.md` and loaded its cross-cutting skills if present
- [ ] I have invoked the `skill` tool for ALL cross-cutting codeflex-* skills listed below
- [ ] I have stated "Stage 1 skills loaded: <list>." in my response

**Stage 2 (after exploration, before design/implementation):**
- [ ] I have checked for scoped rule files (if supported by harness) and identified applicable skills
- [ ] I have invoked the `skill` tool for ALL technology-specific codeflex-* skills matching the identified technologies
- [ ] I have invoked the `skill` tool for ALL client/repository skills matching the identified technologies
- [ ] I have stated "Stage 2 skills loaded: <list>. Technologies detected: <list>." in my response

**If any checkbox is unchecked, STOP and complete it before proceeding.**

### ⛔ CONSEQUENCES OF SKIPPING

**Skipping skill loading is a process failure regardless of:**
- The execution mode (plan, code, explore, review, etc.)
- Whether the resulting code or plan is correct
- Whether you believe the skills are not relevant
- Time pressure or task urgency

Skills exist to prevent entire categories of defects. A correct-looking fix or plan that bypasses standards still introduces unreviewed risk.

### ⛔ CODEFLEX SKILLS — ALWAYS LOAD (Cross-Cutting)

These skills apply to **every** task regardless of technology. You MUST load all of them unconditionally in Stage 1. Do not skip these.

- `codeflex-domain-driven-design`
- `codeflex-code-craftsmanship`
- `codeflex-context-engineering`
- `codeflex-documentation`
- `codeflex-fable-domain`
- `codeflex-fable-judge`
- `codeflex-fable-loop`
- `codeflex-fable-method`
- `codeflex-no-magic-strings`
- `codeflex-subagents`

### ⛔ CODEFLEX SKILLS — LOAD WHEN RELEVANT (Technology-Specific)

Load these in Stage 2 after exploration identifies the technologies involved. If your harness supports scoped rule files (codeflex-scoped-*.md), they provide the authoritative mapping of which skills apply to which file paths. If not, load skills from this list based on the technologies identified during exploration.

Do not substitute codeflex-* skills with generic alternatives.

- *(No technology-specific skills resolved)*

### Client/Repository Skills (Load ALL RELEVANT)

Load these in Stage 2 after exploration identifies the technologies involved. These contain project-specific standards that override or extend CodeFlex defaults. Client skills may also appear in scoped rule files if they have path-specific scopes.

- *(No additional skills resolved)*

### Skill Loading Rules

1. **Stage 1: Always load cross-cutting skills** — Load global cross-cutting skills from `~/.agents/AGENTS.md` (if it exists) first, then the project cross-cutting skills in the "Always Load" section below. Load them unconditionally BEFORE any exploration.
2. **Stage 2: Load technology-specific skills after exploration** — After exploration identifies technologies, use scoped rule files if available to determine which skills apply. If not, use the technology-specific skills lists above based on the technologies identified.
3. **Load ALL matching skills** — If a scoped rule lists a skill (codeflex or client) for files you will touch, or if a technology-specific skill clearly applies to the identified technologies, load it. Do not skip relevant skills.
4. **Load matching client/repository skills** — These apply to the same technologies as above and may also be in scoped rules.
5. **Load additional skills as needed** — Based on the specific technologies identified during exploration.

**CRITICAL:** Cross-cutting skills load in Stage 1 (before exploration). Technology-specific skills load in Stage 2 (after exploration, before design/implementation).

### Task Initialization Checklist

**⚠️ THIS CHECKLIST IS A HARD GATE. ALL ITEMS MUST BE VERIFIED BEFORE ANY NON-SKILL TOOL CALLS.**

**Stage 1 (before exploration):**
- [ ] Checked for `~/.agents/AGENTS.md` (global standards) and loaded its cross-cutting skills if present
- [ ] Loaded ALL cross-cutting codeflex-* skills (always required)
- [ ] Stated "Stage 1 skills loaded: <list>." in response

**Stage 2 (after exploration, before design/implementation):**
- [ ] Checked for scoped rule files (if supported by harness) and identified applicable skills (codeflex and client)
- [ ] Loaded ALL technology-specific codeflex-* skills matching the identified technologies
- [ ] Loaded ALL client/repository skills matching the identified technologies (may be in scoped rules)
- [ ] Loaded additional skills relevant to the identified technologies
- [ ] Understood the mandatory standards from those skills
- [ ] Stated "Stage 2 skills loaded: <list>. Technologies detected: <list>." in response

### Before Every Edit, Not Just Task Start

The checklist above is not a one-time gate. Re-verify Stage 2 before every subsequent file edit for the rest of the task — a later edit can touch a different technology or area than the one you started with. This applies to small or trivial edits too; edit size is never a basis for skipping standards.

### ⛔ Before Declaring the Task Complete

State whether you loaded the required skills at the start. If you did not, say so explicitly and note which standards may not have been applied. This guarantees the gap surfaces instead of going unnoticed.

### Example

Task: "Fix bug in component X"

**Stage 1 (before exploration):**
→ Check for `~/.agents/AGENTS.md`; if present, load its cross-cutting skills.
→ Load cross-cutting skills via skill tool (e.g., codeflex-code-craftsmanship, codeflex-no-magic-strings)
→ STATE: "Stage 1 skills loaded: codeflex-code-craftsmanship, codeflex-no-magic-strings."

**Exploration:**
→ Read source files, search codebase, understand the bug

**Stage 2 (after exploration, before fix):**
→ Identify technologies from exploration (e.g., TypeScript, Vitest)
→ Check for scoped rule files (codeflex-scoped-*.md in harness rules directory). If they exist, read them. If not, identify technologies from exploration.
→ Load technology-specific skills based on scoped rules (if available) or identified technologies. This includes both codeflex skills (e.g., codeflex-vitest) and client/repository skills if listed in scoped rules or matching identified technologies.
→ STATE: "Stage 2 skills loaded: codeflex-vitest, client-custom-linting. Technologies detected: TypeScript, Vitest."

**Implementation:**
→ NOW begin fixing the bug
<!-- codeflex-engineering-standards:end -->

# AGENTS.md

## Project overview

Windows-first Python 3.15+ CLI tool (latest: 3.15.1) for IMAP-to-IMAP mailbox migration with SQLite journaling, destination verification, and resumability. Provider-aware (Outlook, Gmail, Virgin Media, Junara, standard IMAP). Copy-only by default; never modifies source unless explicitly authorized.

## Commands

### Development

```powershell
# Setup (first time)
py -3 -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev]"

# Run tests with coverage (70% minimum)
.\.venv\Scripts\python -m pytest -q --cov=mail_migrator --cov-fail-under=70

# Syntax check
.\.venv\Scripts\python -m compileall -q mail_migrator

# Lint (CI uses this subset)
.\.venv\Scripts\python -m ruff check mail_migrator tests --select E4,E7,E9,F821

# Full ruff check (line-length 110, target py315)
.\.venv\Scripts\python -m ruff check mail_migrator tests
```

### Production

```powershell
# Normal migration (automatic preflight, adaptive transfers, verification)
.\run.ps1

# Trial run (10 messages, non-destructive)
.\run.ps1 --limit 10

# Preview folder mappings without copying
.\run.ps1 --dry-run

# Run preflight checks only
.\run.ps1 --preflight

# Destination-only duplicate scan (read-only)
.\run.ps1 --dedupe-destination

# Quarantine duplicates after review
.\run.ps1 --dedupe-destination --quarantine-duplicates --confirm-destination-email new@outlook.com

# Inspect legacy quarantine folders
.\run.ps1 --inspect-quarantine

# Verify migration against destination
.\run.ps1 --verify

# Repair journalled copies proved missing
.\run.ps1 --repair-missing

# EML backup only
.\run.ps1 --backup-eml D:\MailBackup --backup-only

# Use separate profile
.\run.ps1 --config .\profiles\mum.json
```

```bash
# Linux/macOS equivalents (run.sh)

# Normal migration
./run.sh

# Trial run (10 messages)
./run.sh --limit 10

# Preview folder mappings
./run.sh --dry-run

# Preflight checks only
./run.sh --preflight

# Destination duplicate scan
./run.sh --dedupe-destination

# Quarantine duplicates
./run.sh --dedupe-destination --quarantine-duplicates --confirm-destination-email new@outlook.com

# Inspect legacy quarantine
./run.sh --inspect-quarantine

# Verify migration
./run.sh --verify

# Repair missing
./run.sh --repair-missing

# EML backup
./run.sh --backup-eml /path/to/backup --backup-only

# Use separate profile
./run.sh --config ./profiles/mum.json
```

## Architecture

Single-package Python CLI. Entry point: `mail_migrator.cli:entrypoint` (invoked via `python -m mail_migrator`).

Core modules:
- `config.py`: validated immutable profile schema
- `auth.py`, `credentials.py`: OAuth providers and Windows Credential Manager
- `imap.py`: TLS IMAP sessions, reconnecting operations, per-thread upload sessions
- `providers.py`, `folders.py`: provider policies and special-use folder roles
- `gmail_destination.py`: Gmail label-aware import with `X-GM-MSGID` reconciliation
- `engine.py`: folder-based transfer coordinator with verified upload journal
- `identity.py`: transport-stable identity plus decoded-MIME comparison
- `ledger.py`: WAL SQLite history with destination binding and transfer state
- `audit.py`: remote identity/content verification
- `execution.py`: CLI modes, transfer strategy, adaptive batch sizing
- `preflight.py`: automatic read-only account/folder/disk checks
- `dedupe.py`: independent destination duplicate inventory and quarantine
- `source_cleanup.py`: opt-in verified source MOVE to Trash (never EXPUNGE)
- `backup.py`: source-only resumable EML export
- `locking.py`: OS-level mailbox-pair lock
- `progress.py`: read-only console progress sink
- `reporting.py`: JSON/CSV reports and rotating log

## Testing

- **Framework**: pytest with pytest-cov
- **Coverage requirement**: 70% minimum (enforced in CI)
- **Test location**: `tests/` (16 test files)
- **Test pattern**: uses in-memory fakes instead of live IMAP (see `tests/fakes.py`, `tests/conftest.py`)
- **No live credentials in tests**: all mailbox interactions are simulated
- **Run single test**: `.\.venv\Scripts\python -m pytest tests/test_engine.py -v`

## Configuration

- `config.json`: mailbox profile (source/destination emails, providers, auth methods)
- `microsoft_app.json`: Microsoft OAuth client ID (public-client app registration)
- `google-client-secrets.json`: Google OAuth credentials (if needed)
- `config.example.json` and `microsoft_app.example.json`: templates
- Profiles: `profiles/*.json` for family accounts (independent journals under `state/`)
- State: `state/` (gitignored) holds SQLite journals and reports

## Key constraints

- **Python 3.15+ required** (uses `py` launcher on Windows)
- **Windows-first** but CI tests on Linux too
- **IMAP only**: no contacts, calendars, Outlook rules, or provider-specific settings
- **No EXPUNGE**: source cleanup uses MOVE to Trash; provider handles expiration
- **No blind retries**: ambiguous upload/move outcomes stop and report
- **Destination binding**: journal locks to destination host on first run; endpoint changes refused
- **Gmail quirks**: uses All Mail as physical store; labels via `X-GM-LABELS`; draft state not preserved; source deletion disabled
- **Concurrent runs blocked**: OS-level lock per mailbox pair
- **Exit codes**: 0=success, 1=fatal, 2=completed with warnings, 3=incomplete/missing history, 130=interrupted

## Code style

- **Ruff**: line-length 110, target-version py315
- **Rules**: E4, E7, E9, F, B, UP (syntax errors, pyflakes, bugbear, pyupgrade)
- **Type hints**: used throughout (see `from __future__ import annotations` pattern)
- **No comments unless necessary**: code should be self-explanatory

## CI

GitHub Actions (`.github/workflows/ci.yml`):
- Matrix: Windows + Ubuntu, Python 3.15 + 3.16
- Steps: checkout → setup-python → install → syntax check → pytest with coverage → ruff check
- Coverage uploaded as artifact

## Security notes

- Credentials stored in Windows Credential Manager (via `keyring`)
- OAuth tokens cached separately (Microsoft MSAL, Google auth)
- EML backups are **unencrypted local files**
- Email bodies and passwords never intentionally logged
- Reports contain message subjects/senders; treat as private

## References

- `README.md`: full user documentation and command reference
- `ARCHITECTURE.md`: detailed module responsibilities and transfer protocol
- `CHANGELOG.md`: version history
- `SECURITY.md`: security policy
