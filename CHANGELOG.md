# Changelog

## [0.8.1] — 2026-12-20

### Added — cross-platform identity resolution

- **`crm_mcp.identity`**: normalises emails, phone numbers and WhatsApp JIDs
  into comparable contact keys, so one human arriving as a phone JID on
  WhatsApp, a `+60…` handle on Telegram and an address on email collapses to
  one identity.
- **Identity evidence** (`identity_evidence`): the cross-platform ID card —
  handles grouped by platform, conversation corroboration (where the same
  contact values appear in other platforms' threads), and open identity
  candidates. Evidence carries value **hashes**, never raw contact values.
- **`resolve_identity(query)` MCP tool** (now 18 tools) and
  `crm-mcp identity <query>`: resolve a name / email / phone / handle
  fragment to the canonical person + full handle set + evidence, matching by
  exact handle → normalised contact key → display name. Read-only; merging
  two person rows stays approval-gated (`merge_persons`).
- **New hidden-link signal**: two person rows whose handles normalise to the
  same contact key on different platforms propose a `merge_person` candidate
  (score 0.9) inside every `infer_hidden_links` run.

### Fixed

- `crm-mcp links` and `crm-mcp ontology` were silent: the CLI modules were
  missing `__main__` guards, so `python -m` imported them and exited 0
  without invoking `main`.

## [0.8.0] — 2026-12-20

### Added — contextual layer (conversations → ontology → vault)

- **Entity mentions.** Migration `011_contextual_layer.sql` adds
  `entity_mentions` (which conversations touch which graph entities, with
  episode + message provenance per platform), `concept_mentions` (taxonomy
  labels observed in conversations), `link_candidates` (hidden links, never
  deleted, dismiss/accept only) and `vector(1024)` embedding columns on
  `episodes` and `persons`.
- **Deterministic semantic layer.** `crm_mcp.semantic`: feature-hashed
  lexical embeddings (1024-dim, L2-normalised, no API spend) stored via
  pgvector; episode embeddings cover topic/summary/key points/messages, and
  person embeddings are the normalised mean of their recent episodes.
- **Hidden links.** `crm_mcp.links` proposes relationships not yet in the
  graph, each with deterministic score and evidence (episode/message ids,
  channels, counts): co-participation (`knows`), co-mention (`works_at`,
  `member_of`, `part_of`), co-topic similarity between person embeddings,
  and same-identity merge candidates on disjoint platform handle sets.
  Candidates are proposals only: `crm-mcp links accept` routes through the
  existing approval-gated `assert_edge`/`merge_persons` flow (inferred
  epistemic, never promotion-eligible), `reconcile` syncs candidates with
  approval outcomes, and decided rows are never rewritten. MCP read tools
  `hidden_links` and `person_context`; CLI `crm-mcp links
  infer|list|accept|dismiss|reconcile|overview`.
- **Promotion cycle integration.** Every cycle now runs context build +
  hidden-link inference + reconciliation after extraction
  (`context`, `hidden_links`, `reconciled_links` keys in the cycle result).
- **Vault hidden links.** Exported person notes gain a "Hidden links
  (related CIRM notes)" section: wiki-links to co-participants, accepted
  graph candidates and topic-similar persons — only for notes that already
  exist in `vault_exports` (no dead links), and only structural short ids
  (names stay redacted; related short ids join the fail-closed PII scan).

### Added — platform coverage (read-only)

- `extract_meta` now maps WeChat (`chat_id`/`open_chat_id`/`room_wxid`),
  Slack (`channel_id` + `thread_ts`) and Discord (`parent_channel_id`) in
  addition to WhatsApp, Telegram, Feishu and email; unknown platforms still
  land with whatever thread id they carry.
- Read-only posture is enforced in code: a guard test keeps every
  ingest/context/semantic module free of platform SDKs and network clients.
  CIRM never sends, replies, reacts or triggers any action on any platform.

### Added — ontology-shadow integration (T0)

- `CIRM_ONTOLOGY_TAXONOMY` points at ontology-shadow's derived
  `taxonomy.json`: prefLabels and altLabels become CIRM's concept
  vocabulary — conversations record `concept_mentions`, and matched
  canonical labels ground episode embeddings. Ambiguous aliases are dropped,
  never guessed; unset degrades gracefully; set-but-invalid fails loudly.
- `crm-mcp ontology export` writes redacted per-episode digest prose into
  `CIRM_SHADOW_CORPUS_DIR` for the shadow observer (participants as
  structural short ids, handles and contact values redacted, message text
  never verbatim); the export refuses any directory at or under the live
  vault root. Nothing is automated end to end — CIRM writes files, a human
  runs the shadow loop, proposals stay human-gated, and no T1+ promotion
  (Neo gate) is required or claimed.

## [0.7.1] — 2026-12-20

### Fixed — cross-platform correctness
- **UTF-8 file I/O.** Migrations, eval fixtures/snapshots, session backfill
  and the launchd template round-trip were read/written with the platform
  locale encoding, which mojibakes or crashes on Windows hosts running
  cp1252/cp936. Every reader/writer is now explicitly `encoding="utf-8"`.
- **MCP stdio on Windows.** The stdio transport frames JSON-RPC over stdout,
  which must be UTF-8; Windows pipes default to a locale encoding. All
  entrypoints force UTF-8 on stdout/stderr (`crm_mcp.compat.ensure_utf8_stdio`).
- **UTC timestamps.** `promote.py` and `ingest.py` mixed naive
  `datetime.now()` / `fromtimestamp()` into TIMESTAMPTZ columns, shifting
  episode eligibility, commitment windows and retention TTLs by the host's
  UTC offset (e.g. 8h on a UTC+8 machine). All promotion/ledger timestamps
  are now tz-aware UTC (`promote._utcnow()`).
- **`CIRM_VAULT_ROOT` tilde expansion.** The documented `~/Documents/Vault`
  form never resolved; `~` is now expanded.
- **Windows-safe worker.** `cirm_worker` no longer crashes on the Proactor
  loop: signal registration falls back to `signal.signal`.
- **Bounded DB connects.** New `crm_mcp.db.connect()` caps every connection
  attempt at 10s; a stalled Postgres fails fast instead of hanging the MCP
  tool call, ingest tap or promotion cycle.
- **Clean CLI failures.** `crm-mcp` reports a missing/unreachable database
  as one stderr line with exit 1 instead of a traceback.
- **install_launchd off macOS.** `--load` exits with a pointer to
  `install_systemd` instead of raising `AttributeError` on `os.getuid()`.

### Added — Linux systemd parity
- `deploy/systemd/` templates render five user units: `cirm-mcp-http.service`
  and hourly promote/freshness oneshot+timer pairs with `Persistent=true`.
  Secrets stay in `.env` via `EnvironmentFile=`; the freshness unit's exit 1
  remains a visible failed oneshot — that failure is the alarm.
- `scripts/install_systemd.py --host <ip> [--load]` renders into
  `~/.config/systemd/user`, enables the service and timers, and hints at
  `loginctl enable-linger` for headless hosts. Verified with
  `systemd-analyze verify`.
- `scripts/crm-mcp` gains `migrate`, `http`, `stdio`, `worker`,
  `install-launchd` and `install-systemd` subcommands plus a `uv run`
  fallback, making it the single ops entrypoint on macOS and Linux.

### Added — CI
- `smoke-cross-platform` job (ubuntu/macos/windows): DB-free eval replay
  gate plus an assertion that the CLI fails cleanly without `CRM_DB_URL`.
  Checkout uses portable `base64 | tr -d '\n'` (macOS BSD-compatible).

### Docs
- README: Windows MCP-client stdio config, Linux scheduling section,
  Windows support statement.

## [0.7.0] — 2026-12-19

### Added — standalone container
- `docker-compose.standalone.yml` is now a self-contained stack: `db`
  (Postgres 16 + pgvector, persistent volume), `migrate` (one-shot, gates
  the app), `mcp` and `worker`. Startup order is enforced with
  `service_healthy` / `service_completed_successfully`.
- `docker/initdb/10-cirm-roles.sh` creates `crm_migrator` (owner) and
  `crm_app` (runtime DML only, no DDL, no trigger control) at first init,
  with default privileges for future tables.
- `scripts/cirm_worker.py`: container scheduler that runs the promotion
  cycle and freshness check on an interval (`CIRM_WORKER_INTERVAL_SECONDS`,
  default 3600) and logs JSON lines; `--once` for cron or CI (exits 1 on a failed step or
  stale ingest, like `python -m crm_mcp.freshness`).
- Required secrets use `${VAR:?}`, so compose refuses to start without them.
  Both published ports default to `127.0.0.1`.
- A guard test covers the compose file's bindings and required secrets.

### Fixed
- The Docker image ran the system Python, which lacks the locked
  dependencies, so the container exited at import. `PATH` now points to
  `/app/.venv/bin`.
- Dropped the redundant `apt-get install ca-certificates` layer
  (`python:slim` already ships it).

### Changed
- DOCKER.md documents both modes, with backup, restore, rotation and vault
  ownership steps. The previous `standalone-db` dev profile is replaced.

## [0.6.0] — 2026-12-19

### Added
- Knowledge-graph structure: `organizations` and `projects` are first-class
  nodes. Edges keep the `person | org | project` type tokens and now require a
  closed relation (`works_at`, `leads`, `member_of`, `part_of`, `knows`,
  `introduced_by`), an epistemic status, and live endpoints.
- Migration `010_knowledge_graph.sql`. Edges are append-only. A correction
  retires the old edge and points it at the successor. DELETE is rejected.
  Organizations and projects carry Schema v2 vault columns and appear in
  `cirm_v2_nodes`.
- Read tool `graph_neighborhood` (depth capped at 2). `get_briefing` resolves
  neighbor names from the node tables and returns epistemic status.
- Approval-gated writes `register_entity` and `assert_edge`. Cards carry ids
  and name hashes, not names. Add those two options to the Notion Tool select.

### Verification
- 166 tests passed, including graph relation rules, redacted cards, duplicate
  refusal, supersede, neighborhood lookup, and forbidden deletes.
- Extraction eval replay gate PASS.

## [0.5.0] — 2026-12-13

### Changed — deployment-neutral for public release
Everything specific to one installation is now configuration with neutral
defaults. See the README configuration table.

- **Vault:** `CIRM_VAULT_ROOT` (default `~/Documents/Vault`),
  `CIRM_VAULT_REPORT_DIR` (default `Knowledge/20-Reports/`),
  `CIRM_AUTHORSHIP_TAG` (default `cirm-agent`), `CIRM_VAULT_DOMAINS` (base
  set `knowledge,system,work,personal`) and `CIRM_VAULT_FOLDER_DOMAINS`.
  The frontmatter contract is documented in `docs/VAULT_SCHEMA.md`.
- **Migration 009:** `vault_domain` is checked as a lowercase slug instead of a
  fixed list, and `vault_exports.note_path` as a safe relative `.md` path
  instead of a fixed folder. `schema-check` compares type and status only.
- **Freshness alarm** recipients come from `CIRM_ALARM_RECIPIENTS` (default
  `ops-agent`).
- **launchd:** labels are `<prefix>.crm-mcp-http|crm-promote|crm-freshness`
  with `--label-prefix` / `CIRM_LAUNCHD_PREFIX` (default `io.cirm`).
  Templates are now `deploy/launchd/<agent>.plist.template`.
- **Launchers** renamed to `scripts/cirm_stdio.py` and `scripts/cirm_http.py`.
- **Ingest** defines its own `MessageEvent` protocol; no gateway package is
  referenced.
- `scripts/backfill_sessions.py` takes `--sessions-dir` / `CIRM_SESSIONS_DIR`.
- The client-specific remote bundle became `scripts/remote/` (generic client,
  curl test, config). Its setup script and separate guide were removed;
  `REMOTE.md` covers any client.
- A guard test rejects deployment-specific names in tracked files.

### Fixed
- Approval cards for vault exports were refused for ~2% of persons: the note
  name embeds a short id that is all digits when the person UUID starts with
  8 decimal digits, and the card PII check read it as a phone number. The
  short id is now treated as structural metadata; real phone numbers are still
  rejected.

### Upgrading an existing installation
To keep previous behaviour and note hashes, set in `.env` the values your
installation used before, for example `CIRM_VAULT_ROOT`,
`CIRM_AUTHORSHIP_TAG`, `CIRM_VAULT_DOMAINS`, `CIRM_VAULT_FOLDER_DOMAINS` and
`CIRM_ALARM_RECIPIENTS`. Then:

1. Run `scripts/migrate.py` (applies 009).
2. Point MCP client registrations at `scripts/cirm_stdio.py` (stdio) or
   restart HTTP with `scripts/cirm_http.py`.
3. Re-render launchd agents with your old prefix
   (`scripts/install_launchd.py --label-prefix <old-prefix>`) and reload them.

## [0.4.1] — 2026-12-13

### Security (pre-publication hardening)
- `.gitignore` / `.dockerignore` now block env variants, keys and credential
  files, DB dumps, contact exports, vault output, rendered launchd plists and
  editor/OS noise.
- Removed deployment identifiers from tracked files: tailnet IPs and node
  names (docs and remote-client scripts now use placeholders/env vars), the hard-coded
  Notion approvals database ID, and a hard-coded home directory.
- `NOTION_APPROVALS_DB_ID` is now required (no default); approvals fail closed
  without it. `CIRM_VAULT_ROOT` became configurable.
- Bearer middleware refuses websocket/unknown ASGI scopes instead of passing
  them through unauthenticated.
- CI: `permissions: contents: read`; new gitleaks job over full history.
- `test_no_hardcoded_secrets.py` also rejects tailnet IPs, home paths, Notion
  object IDs and private hostnames.
- Added `SECURITY.md`.

### Fixed
- Vault export refused ~2% of persons permanently: when a person UUID starts
  with 8 decimal digits, the note's short id matched the phone pattern and the
  fail-closed PII check rejected the note. Short ids are now treated as
  structural metadata (after full-UUID scrubbing, so UUIDs are never split
  into phone-like fragments). Real phone numbers are still rejected.
  This was the cause of the intermittent `test_variants_are_redacted` failure.

## [0.4.0] — 2026-12-13

### Changed — DB structure now Schema v2.1 compatible
- Migration `008_schema_v2.sql` maps every promotable entity onto the vault
  frontmatter contract (vault-schema-v2 2.1.1, see `docs/VAULT_SCHEMA.md`) using the
  Graphify bridge column names: `vault_type`, `vault_created`, `vault_status`,
  `vault_domain`, `tags`.
- Vocabularies are enforced in Postgres as domains (`vault_type`,
  `vault_status`, `vault_domain`) and mirrored in `crm_mcp/schema_v2.py`; a test
  fails on drift.
- `vault_type` is fixed per table (generated): persons `entity`, episodes
  `meeting-notes`, memories `distilled`, commitments `plan`, vault_exports
  `report`.
- `vault_status` is derived, never hand-set: memories follow the epistemic
  gate (verified/stated `active`, inferred/temporary `unprocessed`,
  expired/superseded `archived`); commitments open `active`, done `shipped`,
  cancelled/expired `archived`; merged persons `archived`. Episodes are
  editable (default `active`).
- `vault_created` is the real source date: earliest source message `ts` (UTC)
  via trigger; episodes fall back to the extracted `started_at`; persons get
  their earliest message from any handle via
  `cirm_v2_refresh_person_created()` (monotonic, run every promotion cycle).
  No source means `NULL` — never insert/sync time. `created_at` keeps its
  meaning as system insert time and must not be exported as `created`.
- `vault_domain` defaults to `knowledge` (CIRM output lands in `Knowledge/`);
  override per row to another domain.
- `vault_exports.note_path` is constrained to `Knowledge/20-Reports/` (the
  `report` type/location rule).
- Views `cirm_v2_nodes` and `cirm_v2_current_knowledge` (archived and
  unprocessed excluded) give Graphify a single read model.
- Existing rows are backfilled from source messages only.

### Added
- `crm_mcp.schema_v2`: vocabularies, folder-domain map, type/location rules,
  `validate_frontmatter()` and `schema_report()`.
- `crm-mcp schema-check`: conformance report; exits 1 on vocabulary drift.
  Undateable rows are reported, not fabricated.
- The vault exporter validates its frontmatter against Schema v2 and fails
  closed. Note output is byte-identical to v0.3.0, so existing content hashes
  and idempotency keys are unchanged.

### Verification
- 132 tests passed on fresh Postgres 16 + pgvector with all 8 migrations,
  including a backfill test that applies 001–007, seeds legacy rows, then 008.
- Extraction eval replay gate PASS.

## [0.3.0] — 2026-12-12

### Security
- Legacy write tools (`log_interaction`, `resolve_commitment`, `merge_persons`,
  `correct_memory`) now redact Notion approval cards the same way
  `enrich_contacts` and `export_to_vault` do. Cards carry ids, hashes, counts
  and redacted summaries. Names, emails, phones, handles and raw message text
  stay in the local ledger.
- The streamable-HTTP listener requires `CRM_MCP_TOKEN` and fails closed when
  it is unset. `CRM_MCP_HOST` is required and is never `0.0.0.0` unless
  `CRM_MCP_ALLOW_INSECURE_BIND=1` (container publish path only). Loopback
  without a token requires `CRM_MCP_ALLOW_UNAUTHENTICATED_LOCAL=1`.
- Tracked files no longer ship database passwords. `CRM_DB_URL` is required.
  Git history was not rewritten; rotate any password that was committed before
  this release.
- Approval decisions are bound to `payload_hash` and `precondition_hash`.
  The integration token cannot self-approve: `last_edited_by` must be a human
  who is not the bot, and that person must match `Approved By`.
- Migration `007_approval_integrity.sql` makes `approvals` append-only with a
  one-way state machine. Payload columns cannot be rewritten; DELETE is
  rejected. When `crm_app` does not own the table it receives column-level
  UPDATE only.
- Every finalize path re-checks submit-time preconditions and records an error
  audit row on drift, including a plan-hash check for `enrich_contacts`.
- All write MCP tools accept `request_id` for idempotent submit. A replay
  whose tool or payload hash differs from the stored row is refused, and
  finalize executes the ledger payload rather than the arguments of the
  replaying call.

### Added
- launchd templates and `scripts/install_launchd.py` for
  the HTTP server, the hourly promotion cycle and the hourly freshness check.
  Secrets stay in `.env`.
- `crm-mcp promote` and `crm-mcp finalize <request-id>`.
- Episode promotion resolves known handles onto `participant_ids`.
- Remote client and curl probe send `Authorization: Bearer`.

### Verification
- 98 tests passed, including fail-closed cases for redaction, bearer auth,
  tampered hashes, bot self-approval, mismatched request-id replays, stale
  preconditions, and ledger triggers.
- Extraction eval replay gate PASS (commitment F1 1.000, coherence 0.900).

### Operator notes
- Set `CRM_MCP_TOKEN` (`openssl rand -hex 32`) and `CRM_MCP_HOST` in `.env`.
- Apply migration 007. Pending approvals created before this release cannot be
  finalized; reject them and submit again.
- Rotate the database role password, then update `.env`. Do not rewrite git
  history. Optional: move `approvals` ownership to a migrator role (see the
  migration header) so the app role cannot disable the ledger triggers.


## [0.2.2] — 2026-11-30

### Fixed
- **Vault promotion redaction bug:** `build_note` previously added each memory's
  own content (and each commitment's own text) to the redaction secret list, so
  every curated fact became literally `[redacted]`. Facts now survive while
  identity tokens are still removed.
- Redaction is now case-insensitive and token-based for names/orgs, normalizes
  handle variants (`ada.lovelace`, `@ada_lovelace`), and catches 7-digit phone
  numbers. A fail-closed assertion rejects any note with residual PII patterns.
- ISO dates and UUIDs are excluded from the phone-pattern assertion so they are
  not mistaken for contact numbers.

### Verification
- 67 tests passed (new variant-redaction and fact-survival cases included).
- Security audit findings from 2026-11-30 are NOT fixed by this release. In particular: approval cards for the
  legacy write tools carry raw PII, the HTTP MCP listener is unauthenticated,
  and DB credential defaults remain in git history.


## [0.2.1] — 2026-11-29

### Added
- **CIRM → vault promotion**: approval-gated `export_to_vault` MCP tool and
  `crm-mcp contacts export --person-id <uuid>` CLI.
- Migration `006_vault_exports.sql`: idempotent export audit keyed by
  `(person_id, content_hash)`.
- Promotion notes are written to `Knowledge/20-Reports/` with Schema v2
  frontmatter (`type: report`, `domain: knowledge`, `status: active`,
  an authorship tag), source IDs back to CIRM, and
  one-way provenance. Only `verified|stated`, non-expired, non-superseded
  memories are eligible.
- PII redaction at the boundary: names, org, handles, emails, phone numbers and
  raw memory text are removed from the note and from the Notion approval card.
  The card carries only IDs, path, hash and counts.
- The note is rebuilt and its hash re-verified at finalize time; a stale export
  is refused and recorded as an `error` audit row, never written.

### Verification
- 66 tests passed (including PII, idempotency, rejection and stale-hash cases)
  on fresh Postgres with all 6 migrations applied.
- Extraction eval replay PASS. Live Google/macOS adapters remain SKIPPED-ENV.


## [0.2.0] — 2026-11-25

### Added
- **Contact enrichment** from two host-local sources: Google Contacts via
  `gws people searchContacts`, and macOS Contacts via JXA/Contacts framework.
- Migration `005_contact_enrichment.sql`: `contact_sources` staging table and
  `contact_links` with deterministic match method, confidence and approval token.
- `enrich_contacts` MCP tool and `crm-mcp contacts preview|enrich` CLI commands.
  Approval payload/prompt contain only IDs and counts — no names, emails, phones
  or org values. Staging is ingest; linking is approval-gated.
- Deterministic matching: normalized email (0.95) → phone (0.85) → exact
  name+org (0.65); ambiguous/no-match records are skipped.
- On approval: handles added, empty org filled, `stated` contextual memory
  recorded, link status approved, all atomic with the audit row.
- Notion approvals DB `Tool` option `enrich_contacts`.

### Verification
- 61 tests passed against a fresh `cirm_test` Postgres DB with all 5 migrations
  applied; extraction eval replay gate PASS (commitment F1 1.000, coherence 0.900).
- Live adapter calls were **not** exercised: `gws auth status` reports
  `auth_method: none` and macOS Contacts TCC permission is not granted. Recorded
  as SKIPPED-ENV, not a pass.
