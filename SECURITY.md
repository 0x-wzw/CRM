# Security policy

## Reporting a vulnerability

Do not open a public issue. Use GitHub's private vulnerability reporting
("Security" tab → "Report a vulnerability") on this repository.

## Scope and threat model

CIRM stores relationship data about real people. The design assumes:

- **Data stays local.** Postgres runs on the operator's machine. Nothing in this
  repository ships data, fixtures are synthetic, and `.gitignore` blocks env
  files, dumps, contact exports and rendered launchd plists.
- **The HTTP listener is private.** `CRM_MCP_HOST` is required and is never
  `0.0.0.0` by default; `CRM_MCP_TOKEN` (≥16 chars, compared in constant time)
  is required except for an explicit loopback-only opt-in. DNS-rebinding
  protection is on, and non-HTTP ASGI scopes are refused.
- **Writes are human-approved.** Every write tool goes through a Notion approval
  card. The approvals ledger is append-only (DB triggers), binds payload and
  precondition hashes, and refuses integration self-approval.
- **PII stops at the boundary.** Approval cards carry IDs, hashes and counts
  only. Vault exports are redacted and fail closed on residual email/phone
  patterns or identity tokens.
- **No secrets in source.** `CRM_DB_URL`, `CRM_MCP_TOKEN`, `NOTION_API_TOKEN`
  and `NOTION_APPROVALS_DB_ID` come from the environment with no defaults.
  Secret scanning is gitleaks with the repository's `.gitleaks.toml`: the
  default rules plus a rule for PostgreSQL connection URIs with literal
  passwords, and an allowlist for the documented placeholder and
  `${VAR:-default}` interpolation forms. The public repo's CI runs it over the
  full history; on the private deployment repo GitHub Actions is disabled, so
  the gate there is the tracked `.githooks/pre-push` hook (`git config
  core.hooksPath .githooks`), which scans the commits being pushed.
  `tests/test_no_hardcoded_secrets.py` additionally rejects literal DB
  passwords (retired values are matched by SHA-256 digest only),
  private-network IPs, home paths, Notion object IDs, private hostnames and
  deployment-specific names in public-release files. This is pattern-based
  scanning, not a proof: keep credentials out of tracked files.

## Operator checklist

- Generate tokens with `openssl rand -hex 32`; rotate on suspicion.
- Keep the published port on loopback or a private IP, and restrict it with a
  network ACL (for example a Tailscale ACL) to the nodes that need it.
- Run the app as a role that does not own the `approvals` table
  (see `migrations/007_approval_integrity.sql`).
