# CIRM on Docker

Two modes. Pick one.

| Mode | File | Database | Scheduler | Use when |
|---|---|---|---|---|
| **Standalone** | `docker-compose.standalone.yml` | Postgres 16 + pgvector in a container | `worker` container | New install, server, or anything without a host Postgres |
| **Host DB** | `docker-compose.yml` | Your existing host Postgres | launchd / cron on the host | You already run CIRM natively and only want MCP containerised |

## Standalone container (recommended)

One command brings up the whole stack:

| Service | Image | Role | Lifetime |
|---|---|---|---|
| `db` | `pgvector/pgvector:pg16` | Postgres, data in the `pgdata` volume | Long-running |
| `migrate` | `cirm-mcp:local` | Applies `migrations/` as `crm_migrator`, then exits 0 | One-shot, every `up` |
| `mcp` | `cirm-mcp:local` | MCP server (StreamableHTTP, bearer auth) as `crm_app` | Long-running |
| `worker` | `cirm-mcp:local` | Promotion cycle + freshness check every hour as `crm_app` | Long-running |

Start order is enforced: `db` healthy → `migrate` completed successfully →
`mcp` and `worker`. A failed migration keeps the app down.

### Roles

On first initialisation `docker/initdb/10-cirm-roles.sh` creates two login roles:

- `crm_migrator` owns the database, the `public` schema and every table. Only
  `migrate` uses it.
- `crm_app` is the runtime role: CONNECT, schema USAGE, and
  SELECT/INSERT/UPDATE/DELETE on tables through default privileges. It
  cannot create, alter, drop or truncate tables, and cannot disable
  triggers. Migration 007 narrows it further on `approvals` (no DELETE,
  UPDATE limited to the decision columns), so the audit trail stays
  append-only.

The `postgres` superuser is used only by the init script. Every role
needs a password; there is no trust authentication.

### Configure

Add to `.env` (gitignored). Use hex secrets: they go into connection URLs, so
`@ : / ? #` would break parsing.

```sh
for v in CIRM_DB_SUPERUSER_PASSWORD CIRM_MIGRATOR_PASSWORD CIRM_APP_PASSWORD CRM_MCP_TOKEN; do
  echo "$v=$(openssl rand -hex 32)" >> .env
done
```

Compose refuses to start if any of the four is missing. Remove `CRM_DB_URL`
from `.env` if it points at a host database: the compose file sets the
in-network URLs itself and those take precedence, but a stale value only causes confusion.

Optional settings (defaults shown):

| Variable | Default | Effect |
|---|---|---|
| `CIRM_BIND_IP` | `127.0.0.1` | Host IP the MCP port is published on |
| `CIRM_MCP_PUBLISH_PORT` | `8765` | Host port for MCP |
| `CIRM_DB_BIND_IP` | `127.0.0.1` | Host IP the Postgres port is published on |
| `CIRM_DB_PORT` | `5433` | Host port for Postgres (5433 avoids a native 5432) |
| `CIRM_VAULT_DIR` | named volume `vault` | Host path to bind-mount as the vault |
| `CIRM_WORKER_INTERVAL_SECONDS` | `3600` | Worker tick (minimum 60) |

Every other CIRM setting (`CIRM_VAULT_*`, `CIRM_ALARM_RECIPIENTS`, `NOTION_*`)
is read from `.env` as usual.

### Run

```sh
docker compose -f docker-compose.standalone.yml up -d --build
docker compose -f docker-compose.standalone.yml ps
docker compose -f docker-compose.standalone.yml logs migrate     # applied / skip lines
docker compose -f docker-compose.standalone.yml logs -f worker   # JSON lines
CRM_MCP_URL=http://127.0.0.1:8765/mcp bash scripts/remote/crm_test.sh
```

Set `COMPOSE_FILE=docker-compose.standalone.yml` in your shell to drop the
`-f` flag.

The worker emits one JSON object per line: `worker_started`,
`promotion_cycle` (counts), `freshness_ok`, `missing_ingest_alarm`,
`promotion_failed` / `freshness_failed` (with traceback), `worker_stopped`.
On an empty database `missing_ingest_alarm` is expected until ingest runs.
One-off run; exits 1 if a step fails or ingest is stale:

```sh
docker compose -f docker-compose.standalone.yml run --rm worker \
  python scripts/cirm_worker.py --once
```

### Vault

By default the vault is the named volume `vault`, mounted at `/vault`. To
write into a real Obsidian vault on the host:

```sh
echo "CIRM_VAULT_DIR=/path/to/Vault" >> .env
sudo chown -R 10001 /path/to/Vault   # the container runs as uid 10001
```

Without the ownership change, Linux hosts deny writes. Docker Desktop and
Colima on macOS map ownership automatically.

### Ingest from the host

Ingest stays with your gateway. Point it at the container's Postgres as `crm_app`:

```sh
CRM_DB_URL=postgresql://crm_app:${CIRM_APP_PASSWORD}@127.0.0.1:5433/crm
```

### Backup and restore

```sh
docker compose -f docker-compose.standalone.yml exec -T db \
  pg_dump -U postgres -Fc crm > cirm-$(date +%F).dump

docker compose -f docker-compose.standalone.yml exec -T db \
  pg_restore -U postgres -d crm --clean --if-exists < cirm-YYYY-MM-DD.dump
```

Dumps contain personal data. Store them encrypted and keep them out of git
(`*.dump` is ignored).

### Upgrade

```sh
git pull
docker compose -f docker-compose.standalone.yml up -d --build
```

`migrate` runs again and skips migrations already applied.

### Rotate passwords

Init scripts run only on an empty volume, so changing `.env` alone does
nothing. Change the password in Postgres first, then in `.env`, then recreate:

```sh
docker compose -f docker-compose.standalone.yml exec db \
  psql -U postgres -c "ALTER ROLE crm_app PASSWORD 'NEW_HEX'"
# update CIRM_APP_PASSWORD in .env
docker compose -f docker-compose.standalone.yml up -d --force-recreate mcp worker
```

### Remove

```sh
docker compose -f docker-compose.standalone.yml down      # keeps data
docker compose -f docker-compose.standalone.yml down -v   # DELETES the database and vault volumes
```

## Host DB mode

- **Container:** MCP server only, built from `Dockerfile`, dependencies
  pinned by `uv.lock`.
- **Host:** Postgres with pgvector (the `crm` database), ingest, and the
  launchd/cron jobs.

The entrypoint rewrites `CRM_DB_URL` from `@localhost:` to
`@host.docker.internal:` inside the container and waits for Postgres before
starting MCP. Secrets come from `.env` via `env_file`.

```sh
docker compose up -d --build
docker compose logs -f mcp
CRM_MCP_URL=http://127.0.0.1:8765/mcp bash scripts/remote/crm_test.sh
```

Revert to native: `docker compose down`, then `.venv/bin/python scripts/cirm_http.py`.
The stdio launcher (`scripts/cirm_stdio.py`) always runs natively.

## Prerequisites

Docker with Compose v2.24 or later (`env_file` with `required: false`). On
macOS without Docker Desktop:

```sh
brew install docker docker-compose colima
colima start --cpu 2 --memory 4
```

## Exposure

Both modes publish on `127.0.0.1` by default. To reach MCP from other
machines, set `CIRM_BIND_IP` to a private interface (Tailscale, WireGuard,
LAN). Do **not** publish to `0.0.0.0`, and never expose Postgres beyond
loopback unless the network is private and you need host ingest from elsewhere.

## Notes

- `.env` is gitignored and never baked into the image (`.dockerignore`).
- The image runs as the unprivileged user `cirm` (uid 10001) from the
  project virtualenv at `/app/.venv`.
- No credential has a default value.
