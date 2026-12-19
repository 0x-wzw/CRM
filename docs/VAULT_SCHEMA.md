# Vault frontmatter contract (Schema v2.1)

CIRM promotes curated facts into a Markdown knowledge vault (any folder of
`.md` files with YAML frontmatter; Obsidian-compatible). Every note CIRM writes,
and every promotable database row, follows this contract. The schema id is
`vault-schema-v2`, version `2.1.1` (`crm_mcp.schema_v2.SCHEMA_ID/SCHEMA_VERSION`).

## Required keys

| Key | Rule |
|---|---|
| `type` | One of the fixed types below. Some types must live in a given folder. |
| `created` | `YYYY-MM-DD`. The real source date. Never the sync or insert time. |
| `domain` | One of the configured domains. Not required for `Daily/` notes. |
| `status` | One of the fixed statuses. Required under `Knowledge/` and `System/Wiki/`. |

`tags` is recommended, not required. `stage` is deprecated. A note whose
`created` equals its `synced` value is rejected, because that pattern means the
sync time was copied into `created`.

## Types (fixed)

`entity`, `concept`, `comparison`, `query`, `moc`, `index`, `report`, `raw`,
`distilled`, `template`, `daily`, `meeting-notes`, `handoff`, `system`,
`reference`, `guide`, `plan`, `analysis`, `log`, `database`, `project-note`,
`project-review`, `workflow`, `wiki`.

Location rules (a type with a rule must sit under one of its folders):

| Type | Folder(s) |
|---|---|
| `report` | `CIRM_VAULT_REPORT_DIR` (default `Knowledge/20-Reports/`) |
| `daily` | `Daily/` |
| `raw` | `Knowledge/00-Raw/`, `System/Wiki/raw/` |
| `distilled` | `Knowledge/30-Distilled/` |
| `template` | `Knowledge/40-Templates/`, `Knowledge/_Scaffolds/` |
| `concept`, `entity`, `comparison`, `query` | `System/Wiki/` |

## Statuses (fixed)

`unprocessed`, `active`, `draft`, `shipped`, `published`, `archived`.
`archived` and `unprocessed` are excluded from "current knowledge" views.

## Domains (configurable)

The base set is `knowledge`, `system`, `work`, `personal`. Add your own with
`CIRM_VAULT_DOMAINS=acme,lab` (lowercase slugs). The database checks only the
slug shape (migration 009); the application checks membership.

The domain is normally derived from the folder. Defaults:

| Folder | Domain |
|---|---|
| `Knowledge/`, `Inbox/` | `knowledge` |
| `System/`, `handoffs/` | `system` |
| `Work/` | `work` |
| `Personal/`, `People/` | `personal` |

Add or override rules with `CIRM_VAULT_FOLDER_DOMAINS=Work/Acme/=acme,Lab/=lab`.
The most specific folder wins. A note whose domain differs from its folder's is
valid; the validator records it as a `domain_override` warning.

## How CIRM maps its tables

| Table | `type` | `status` | `created` |
|---|---|---|---|
| `persons` | `entity` | `archived` if merged, else `active` | earliest message from any of the person's handles |
| `episodes` | `meeting-notes` | editable, default `active` | earliest source message, else `started_at` |
| `memories` | `distilled` | verified/stated `active`, inferred/temporary `unprocessed`, expired/superseded `archived` | earliest source message |
| `commitments` | `plan` | open `active`, done `shipped`, otherwise `archived` | earliest source message |
| `vault_exports` | `report` | — | export date (the note's authorship date) |

`created` is `NULL` when no source exists; it is reported by
`crm-mcp schema-check`, never invented. Columns use the Graphify bridge names
`vault_type`, `vault_created`, `vault_status`, `vault_domain`, `tags`. Read
models: `cirm_v2_nodes`, `cirm_v2_current_knowledge`.

## Validating

```python
from crm_mcp.schema_v2 import validate_frontmatter
validate_frontmatter({"type": "report", "created": "2026-01-01",
                      "domain": "knowledge", "status": "active"},
                     "Knowledge/20-Reports/a.md")
# {"errors": [], "warnings": ["no_tags"]}
```

```bash
./scripts/crm-mcp schema-check   # exit 1 if type/status vocabularies drift from the DB
```
