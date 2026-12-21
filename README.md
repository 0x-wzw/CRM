# CIRM — Conversation Intelligence & Relationship Memory

![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
![Postgres 16 + pgvector](https://img.shields.io/badge/postgres-16%20%2B%20pgvector-336791.svg)
![MCP](https://img.shields.io/badge/protocol-MCP-black.svg)

A self-hosted MCP server that turns your message history into relationship
memory: who people are, what you discussed, and what each side committed to.
Any MCP client (desktop assistants, agent frameworks, custom bots) can query
it. Every write waits for a human approval.

The Python package and database keep their original names, `crm_mcp` and
`crm`.

## Design

- **Separate from agent memory.** CIRM has its own Postgres database and is
  reachable only through MCP. It is not the agent's RAG store.
- **Immutable ledger.** Raw messages land in an append-only ledger from a
  gateway event tap. Extraction derives episodes, memories and commitments
  from it, with message ids as provenance.
- **Epistemic gating.** Each memory is `verified`, `stated`, `inferred` or
  `temporary`. Only `verified` and `stated` facts are promoted.
- **Human-approved writes.** Write tools create a card in a Notion database
  and run only after a human approves it there. An agent cannot approve its
  own request. Finalize re-checks hashes and preconditions, and the approvals
  ledger is append-only.
- **One-way promotion.** Curated, PII-redacted facts can be exported to a
  Markdown vault (Obsidian-compatible). Nothing flows back from the vault.
- **Fail closed.** The HTTP listener does not start without a bind address and
  a bearer token. A vault note that still contains an email, phone number or
  identity token is refused.

## Requirements

- Python 3.11+, [uv](https://docs.astral.sh/uv/)
- PostgreSQL 16 with `pgvector`
- A Notion integration token and an approvals database (for writes)
- Optional: Docker, a private network such as Tailscale or WireGuard for
  remote clients, macOS for the launchd agents and the macOS Contacts
  adapter, Linux for the systemd user units. Windows is supported natively
  for the stdio/HTTP servers and the `crm-mcp` console script (no launchd/
  systemd scheduling); the macOS Contacts adapter is macOS-only.

## Quick start

### Option A — standalone container (recommended)

Postgres + pgvector, migrations, the MCP server and a scheduler worker in one
stack. Needs Docker with Compose v2.24+.

```bash
git clone <this-repo-url> cirm && cd cirm
for v in CIRM_DB_SUPERUSER_PASSWORD CIRM_MIGRATOR_PASSWORD CIRM_APP_PASSWORD CRM_MCP_TOKEN; do
  echo "$v=$(openssl rand -hex 32)" >> .env
done
docker compose -f docker-compose.standalone.yml up -d --build
set -a; . ./.env; set +a
CRM_MCP_URL=http://127.0.0.1:8765/mcp bash scripts/remote/crm_test.sh   # expect PASS
```

Optional settings (Notion approvals, vault path, ports) are listed in
`.env.example`. Details, backups and password rotation: [DOCKER.md](DOCKER.md).

### Option B — native

```bash
git clone <this-repo-url> cirm && cd cirm
uv sync --frozen
cp .env.example .env          # set CRM_DB_URL, CRM_MCP_TOKEN, NOTION_* at minimum
uv run python scripts/migrate.py
./scripts/crm-mcp status
```

Connect a local MCP client over stdio:

```json
{
  "mcpServers": {
    "crm": {
      "command": "/path/to/cirm/.venv/bin/python",
      "args": ["/path/to/cirm/scripts/cirm_stdio.py"]
    }
  }
}
```

On Windows, point the same config at the venv interpreter (backslashes
escaped in JSON) — the stdio launcher forces UTF-8 on the protocol stream:

```json
{
  "mcpServers": {
    "crm": {
      "command": "C:\\path\\to\\cirm\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\cirm\\scripts\\cirm_stdio.py"]
    }
  }
}
```

The launcher puts `src/` on the path and loads this project's `.env`, so
database and Notion credentials never go into the client's config.

Serve over HTTP for remote clients (see [REMOTE.md](REMOTE.md)):

```bash
CRM_MCP_HOST=127.0.0.1 uv run python scripts/cirm_http.py   # or a private IP
```

## Tools (18)

| Read | Approval-gated write |
| --- | --- |
| `search_contacts`, `get_briefing`, `thread_history`, `open_commitments`, `person_by_handle`, `graph_neighborhood`, `person_context`, `hidden_links`, `resolve_identity` | `log_interaction`, `resolve_commitment`, `merge_persons`, `correct_memory`, `enrich_contacts`, `export_to_vault`, `register_entity`, `assert_edge`, `finalize_approval` |

Each write tool accepts a `request_id` for idempotent submission and returns
it. See [APPROVALS.md](APPROVALS.md) for the approval database and lifecycle.

## Configuration

All settings come from the environment (`.env`). Secrets are never written to
plists, images or client configs.

| Variable | Default | Purpose |
|---|---|---|
| `CRM_DB_URL` | required | Postgres DSN |
| `CRM_MCP_HOST` | required for HTTP | Bind address: loopback or a private IP. Never `0.0.0.0` outside a container. |
| `CRM_MCP_PORT` | `8765` | HTTP port |
| `CRM_MCP_TOKEN` | required for HTTP | Bearer secret (`openssl rand -hex 32`) |
| `CRM_MCP_ALLOW_UNAUTHENTICATED_LOCAL` | unset | `1` allows token-less HTTP on loopback only |
| `CRM_MCP_ALLOW_INSECURE_BIND` | unset | `1` allows `0.0.0.0` inside a container, token still required |
| `NOTION_API_TOKEN` | required for writes | Notion integration token |
| `NOTION_APPROVALS_DB_ID` | required for writes | Approvals database id |
| `CIRM_VAULT_ROOT` | `~/Documents/Vault` | Vault directory for promotion |
| `CIRM_VAULT_REPORT_DIR` | `Knowledge/20-Reports/` | Folder for CIRM report notes |
| `CIRM_AUTHORSHIP_TAG` | `cirm-agent` | Writer tag on each note. It is part of the note body, so changing it changes note hashes. |
| `CIRM_VAULT_DOMAINS` | none | Extra vault domains, comma-separated |
| `CIRM_VAULT_FOLDER_DOMAINS` | none | Folder-to-domain rules, `Work/Acme/=acme,...` |
| `CIRM_ALARM_RECIPIENTS` | `ops-agent` | Freshness alarm recipients, comma-separated |
| `CIRM_LAUNCHD_PREFIX` | `io.cirm` | Reverse-DNS prefix for launchd labels |
| `CIRM_SESSIONS_DIR` | none | Session-transcript folders for `backfill_sessions.py` |
| `CIRM_ONTOLOGY_TAXONOMY` | none | Path to the ontology-shadow `taxonomy.json`; enables concept grounding |
| `CIRM_SHADOW_CORPUS_DIR` | none | Staging directory for redacted episode digests (`crm-mcp ontology export`) |
| `CIRM_BIND_IP` | `127.0.0.1` | Host IP that Docker publishes the port on |
| `CIRM_WORKER_INTERVAL_SECONDS` | `3600` | Tick of `scripts/cirm_worker.py` (container scheduler) |

## Ingest

CIRM does not ship a messaging bridge and is **strictly read-only toward every
platform** — it never sends, replies, reacts or triggers any action. Feed it
from your gateway by passing events that match the `crm_mcp.ingest.MessageEvent`
protocol (a `platform` string and a `metadata` dict) to `process_event()` or
`process_events_batch()`. Thread keys are mapped out of the box for WhatsApp,
Telegram, WeChat, Slack, Discord, Feishu and email; any other platform lands
in the ledger with whatever thread id it carries. A guard test keeps every
ingest/context/semantic module free of platform SDKs and network clients.

To seed the ledger from existing agent transcripts (JSON files):

```bash
uv run python scripts/backfill_sessions.py --sessions-dir ~/agent/sessions
```

Every successful ingest heartbeats a canary row used by the freshness monitor.

## Contextual layer (v0.8.0)

The contextual layer connects the conversation ledger to the knowledge graph
deterministically, with no API spend. Each promotion cycle runs
`build_context` and `infer_hidden_links` after the extraction steps:

1. **Entity mentions** — every episode is scanned for the live graph nodes it
   touches (participants directly; orgs/projects/persons by name or handle)
   into `entity_mentions`, with episode + message provenance per platform.
2. **Semantic layer** — episodes and persons carry `vector(1024)` hashed-
   lexical embeddings (deterministic, pgvector cosine). Two conversations
   about the same topics sit close together; a model-backed embedder can
   replace `crm_mcp.semantic.embed_text` later without schema changes.
3. **Hidden links** — `link_candidates` holds relationships *not yet* in the
   graph, each with deterministic score and evidence (episode/message ids,
   channels, counts): co-participation (`knows`), co-mention (`works_at`,
   `member_of`, `part_of`), co-topic similarity between person embeddings,
   and same-identity merge candidates. Nothing is auto-applied.

```bash
./scripts/crm-mcp links infer        # contextualise + propose (also runs in every promotion cycle)
./scripts/crm-mcp links list         # open candidates with evidence
./scripts/crm-mcp links accept <id>  # submit an approval-gated edge/merge (human approves in Notion)
./scripts/crm-mcp links reconcile    # sync candidates with approval outcomes
./scripts/crm-mcp links overview     # coverage snapshot
```

MCP read tools: `hidden_links(entity_type?, entity_id?, status, limit)` and
`person_context(person_id)` — the contextual brief (episodes, entity links,
ontology concepts).

Vault notes gain a **Hidden links** section: wiki-links to related CIRM notes
that were not obvious before (co-participants, accepted graph candidates,
topic similarity). Only structural short ids appear — names stay redacted,
and only notes that already exist in `vault_exports` are linked, so there are
no dead links.

## Ontology-shadow integration (T0)

CIRM integrates with the **ontology-shadow** T0 observation harness (seed →
observe → propose → validate → human apply → rebuild → evaluate) in two
strictly read-only directions:

- **Consume:** set `CIRM_ONTOLOGY_TAXONOMY` to the shadow's derived
  `taxonomy.json`. Its prefLabels and altLabels give CIRM a concept
  vocabulary: conversations mentioning a type or alias record
  `concept_mentions`, and matched canonical labels ground the episode
  embeddings so co-topic relevance follows the shared taxonomy. The file is
  only ever read; unset degrades gracefully.
- **Feed:** `./scripts/crm-mcp ontology export --out <staging-dir>` (or
  `CIRM_SHADOW_CORPUS_DIR`) writes redacted per-episode digest prose —
  participants as structural short ids, handles and contact values redacted,
  message text never verbatim — exactly the sanitized corpus the shadow
  observer mines. Nothing is automated end to end: CIRM writes files, a human
  runs the shadow loop, proposals stay human-gated. No T1+ promotion happens
  here, so no Neo gate is required — and none is claimed. The export refuses
  any directory at or under the live vault root.

```bash
./scripts/crm-mcp ontology status    # taxonomy version, labels, concept coverage
./scripts/crm-mcp ontology export    # redacted corpus for the shadow observer
```

## Operations

```bash
./scripts/crm-mcp status [--json]     # last ingest, canary age, last promotion, open commitments
./scripts/crm-mcp freshness           # exit 1 and print an alarm when ingest is older than 1h
./scripts/crm-mcp promote             # one promotion cycle
./scripts/crm-mcp finalize <id>       # finalize an approved card
./scripts/crm-mcp schema-check        # vault schema conformance; exit 1 on vocabulary drift
./scripts/crm-mcp eval --gate         # extraction eval replay gate (no API spend)
```

**Freshness.** "Connected" is not "working": a new row is the only liveness
signal that cannot lie. When the canary is older than one hour, the alarm goes
to `CIRM_ALARM_RECIPIENTS` (operator agents), never to the human first, and
briefs mark the silence as `unverified`.

**Scheduling on macOS.** Templates in `deploy/launchd/` render three agents
(`<prefix>.crm-mcp-http`, `<prefix>.crm-promote` hourly,
`<prefix>.crm-freshness` hourly) without copying secrets into the plists:

```bash
uv run python scripts/install_launchd.py --host <private-ip> --label-prefix com.example.cirm
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.cirm.crm-mcp-http.plist
```

**Scheduling on Linux.** `deploy/systemd/` renders five *user* units — the
HTTP service, plus hourly promote/freshness oneshot+timer pairs with
`Persistent=true`. Secrets stay in `.env` (loaded via `EnvironmentFile=`);
the freshness unit exits 1 when the canary is stale, which stays visible as
a failed oneshot — that failure is the alarm:

```bash
uv run python scripts/install_systemd.py --host <private-ip>          # render
uv run python scripts/install_systemd.py --host <private-ip> --load   # render + enable
sudo loginctl enable-linger $USER                                     # keep alive after logout
journalctl --user -u cirm-mcp-http -f
```

On Windows, run the same commands from Task Scheduler, or use
`./scripts/crm-mcp worker --interval 3600` in a long-lived process.

**Docker.** See [DOCKER.md](DOCKER.md). Two modes:

- **Standalone:** `docker compose -f docker-compose.standalone.yml up -d --build`
  runs Postgres + pgvector, migrations, the MCP server and a scheduler worker,
  with separate owner and runtime database roles. Needs four secrets in `.env`.
- **Host DB:** `docker compose up -d --build` runs only the MCP server against
  your existing host Postgres.

Ingest stays with your gateway in both modes.

### Upgrading an existing deployment (pre-0.8 installs)

Deployments created before v0.8.0 (bare `mcp.run` launcher, no token auth,
no contextual layer) upgrade in place — the migration chain is additive and
`schema_migrations` tracks what is missing:

```bash
git pull                                   # same remote, fast-forward
uv sync --frozen                           # deps for the new modules
pg_dump "$CRM_DB_URL" > ~/cirm-backup-$(date +%Y%m%d-%H%M).sql   # insurance first
uv run python scripts/migrate.py           # applies 007..011 in order
```

Then point the service at the new entrypoint. The old `hermes_mcp_launch_*`
scripts are gone; the HTTP server is `scripts/cirm_http.py`, which loads the
root `.env` itself and **refuses to bind a private interface without
`CRM_MCP_TOKEN`** (loopback needs `CRM_MCP_ALLOW_INSECURE_BIND=1`). With
launchd, repoint the plist argument and add the env keys:

```bash
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:1 $PWD/scripts/cirm_http.py" \
  ~/Library/LaunchAgents/<prefix>.crm-mcp-http.plist
# .env gains: CRM_MCP_TOKEN, CIRM_VAULT_ROOT, CIRM_VAULT_REPORT_DIR,
#             CIRM_AUTHORSHIP_TAG, CIRM_VAULT_FOLDER_DOMAINS,
#             CIRM_ONTOLOGY_TAXONOMY, CIRM_SHADOW_CORPUS_DIR
launchctl bootout gui/$(id -u)/<prefix>.crm-mcp-http 2>/dev/null || true
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<prefix>.crm-mcp-http.plist
```

Remote clients must add the matching bearer header — an unauthenticated
`initialize` now returns HTTP 401 by design:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://<host>:<port>/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
# expect 401 without Authorization, and an mcp-session-id with it
```

Verify after restart: `/health` on the API mode or a tools/list call —
v0.8.1 serves **18 tools** including `resolve_identity`, `hidden_links` and
`person_context`, and `./scripts/crm-mcp ontology status` should report the
taxonomy version and label count when `CIRM_ONTOLOGY_TAXONOMY` is set.
Never run the test suite against a deployment database: the conftest
autouse fixture truncates every table in `CRM_DB_URL`.

## Contact enrichment

Stage contacts from Google (`gws people searchContacts`) or macOS Contacts
(JXA), then propose deterministic links to CIRM persons:

```bash
./scripts/crm-mcp contacts preview --source google
./scripts/crm-mcp contacts enrich --source all --mode submit
```

Matching is by normalized email (0.95), normalized phone (0.85), then exact
name and org (0.65). Ambiguous records are skipped, never guessed. The approval
card carries ids and counts only; no contact value reaches an LLM or Notion.

## Vault promotion

```bash
./scripts/crm-mcp contacts export --person-id <uuid> --mode submit
# approve in Notion, then:
./scripts/crm-mcp contacts export --person-id <uuid> --mode wait
```

This writes `<CIRM_VAULT_REPORT_DIR>/<date>-CIRM-Person-<id>.md` with Schema v2
frontmatter and source ids back to CIRM. Names, orgs, handles, emails, phone
numbers and raw message text are redacted, and the note is rebuilt and
hash-checked at finalize. The database follows the same frontmatter contract;
see [docs/VAULT_SCHEMA.md](docs/VAULT_SCHEMA.md).

## Extraction evaluation

`tests/fixtures/eval_threads.json` holds synthetic threads with gold
commitments, memories and episodes. Recorded model outputs in
`src/crm_mcp/eval_snapshots.json` run through the real parsing path and are
scored for commitment precision/recall/F1, epistemic accuracy and episode
coherence. The gate fails on regression. After changing a prompt or schema,
re-record with `uv run python scripts/record_eval_snapshots.py --live` and
commit the snapshots with the change.

## Knowledge graph (v0.6.0)

CIRM's graph is relationship structure, not a second semantic memory. Nodes are
people, organizations, and projects. Edges use a closed relation set and the
same epistemic labels as memories (`verified`, `stated`, `inferred`). Inferred
edges stay labeled and are not promotion-eligible.

```bash
# approve in Notion, then finalize
# register_entity / assert_edge / graph_neighborhood
```

- `register_entity` creates an organization or project. The approval card has a
  name hash, not the name.
- `assert_edge` links two live nodes. `supersedes_edge_id` corrects an edge
  without deleting the old row.
- `graph_neighborhood` returns at most two hops of active edges.
- Add `register_entity` and `assert_edge` to the Notion approvals Tool select.
- Apply migration `010_knowledge_graph.sql`.

## Tests

```bash
CRM_DB_URL=postgresql://crm_app:REPLACE_ME@localhost:5432/crm uv run python -m pytest -q
```

On the public repo, CI runs the suite against Postgres 16 + pgvector, the
eval gate, a cross-platform smoke matrix (Linux, macOS, Windows: eval replay
+ clean CLI failure, no DB needed), and a gitleaks scan of the full history
using `.gitleaks.toml` (default rules plus a PostgreSQL-URI literal-password
rule and an allowlist for documented placeholder/interpolation forms). Private
deployment checkouts where GitHub Actions is disabled use the tracked
`.githooks/pre-push` hook (`git config core.hooksPath .githooks`). See
[SECURITY.md](SECURITY.md) to report a vulnerability.

## License

[MIT](LICENSE).
