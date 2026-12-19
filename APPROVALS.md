# CRM Write Approvals — configuration

The approval-gated write tools (Task 7) create a Notion card for every mutation and
only execute the write after a **human** sets `Status = approved` and fills
`Approved By` on that card in Notion. Agent-to-agent "approved" is not approval.

## Environment

Set these in the project's `.env`:

```
CRM_DB_URL=postgresql://crm_app:REPLACE_ME@localhost:5432/crm
NOTION_API_TOKEN=<Notion integration token with access to the database>
NOTION_APPROVALS_DB_ID=<your-approvals-db-id>   # "CRM Write Approvals" (required, no default)
```

Create the database anywhere in your workspace, share it with the integration,
and copy its id. There is no default: writes fail closed until it is set.

## Approval database schema

| Property | Type | Purpose |
|---|---|---|
| Agent | Title | Agent identifier |
| Tool | Select | log_interaction / resolve_commitment / merge_persons / correct_memory / enrich_contacts / export_to_vault / register_entity / assert_edge |
| Status | Select | `pending` → `approved` / `rejected` (human sets this) |
| Payload | Rich text | JSON tool arguments |
| Prompt | Rich text | Human-readable request + BEFORE snapshot |
| Request ID | Rich text | Correlation key with `approvals.request_id` |
| Approved By | People | Set by human in Notion; required for execution |
| Approved At | Date | Set by human |
| Created At | Date | Set by tool |

## Flow

1. Every write tool (`log_interaction`, `resolve_commitment`, `merge_persons`,
   `correct_memory`, `enrich_contacts`, `export_to_vault`, `register_entity`,
   `assert_edge`) creates a pending
   card and an `approvals` row. Pass `request_id` to replay a submit without a
   second card. No mutation has happened yet.
2. The Notion card carries ids, hashes, counts and a redacted summary. Raw
   names, emails, phones, handles and message text stay in the local ledger.
   The Payload property starts with `payload_hash` and `precondition_hash`.
3. A human opens the card and sets Status to approved or rejected, and sets
   Approved By to themselves. The integration token can edit those properties,
   so finalize also requires `last_edited_by` to be a person other than the
   integration, and that person must match Approved By.
4. `crm-mcp finalize <request-id>` (or `finalize_approval`) re-reads the
   decision, checks the hashes against the ledger, re-checks submit-time
   preconditions, then executes the write and the audit update in one
   transaction. Drift, a stale contact plan, a stale vault hash, a missing
   human, or a bot-edited card records `status='error'` and performs no write.
   A human rejection logs `result='rejected'` and performs no write.
   `mode='wait'` polls Notion (bounded timeout) and finalizes the same way.

## Ledger (migration 007)

`approvals` is append-only. Inserts must be `pending` and carry both hashes.
Updates may move `pending` to `approved`, `rejected`, `error` or `expired`
once, and cannot change the payload, hashes, token, or request id. DELETE is
rejected. A table owner can still disable triggers, so production should
reassign ownership to a migrator role (SQL in the migration header) and let
`crm_app` hold INSERT plus column-level UPDATE only.

Pending rows created before migration 007 have no hashes and cannot be
finalized. Reject them in Notion and submit again.

## Audit ledger

Migration `004_approval_gates.sql` extends `approvals` with `status`,
`before_state`, `after_state`, `approved_by`, `notion_url`, `error_message`,
`updated_at`, and a unique index on `request_id` (idempotent retries).
Every executed write records the agent, tool call, approval token (Notion page
ID), and before/after snapshots.

## Tests

```
export $(grep -v '^#' .env | xargs)
uv run python -m pytest -q
```
Tests mock Notion entirely (no API calls in CI); only the local `crm` DB is used.
