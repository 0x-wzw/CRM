#!/bin/sh
# Container entrypoint for CIRM.
# 1. Ingest stays on the host, so its CRM_DB_URL still says localhost. Inside the
#    container the host is reachable as host.docker.internal — rewrite only the
#    host part, leaving credentials exactly as supplied (never echoed).
# 2. Wait for Postgres before launching the MCP server.
set -e

if [ -n "${CRM_DB_URL:-}" ]; then
    CRM_DB_URL=$(printf '%s' "$CRM_DB_URL" | sed \
        -e 's|@localhost:|@host.docker.internal:|g' \
        -e 's|@127\.0\.0\.1:|@host.docker.internal:|g')
    export CRM_DB_URL
fi

python - <<'PY'
import asyncio
import os
import sys

import asyncpg


async def main() -> None:
    dsn = os.environ.get("CRM_DB_URL")
    if not dsn:
        sys.exit("CRM_DB_URL is not set")
    for _ in range(30):
        try:
            conn = await asyncpg.connect(dsn)
            await conn.close()
            return
        except Exception:
            await asyncio.sleep(1)
    sys.exit("Postgres unreachable at CRM_DB_URL")


asyncio.run(main())
PY

exec "$@"
