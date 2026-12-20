"""Database URL lookup and bounded connection helper.

Credentials are never defaulted in source.
"""
from __future__ import annotations

import os

import asyncpg

# A tool call that hangs on connect for a minute feels broken to the agent.
# Bound every connection attempt; the caller surfaces a clean error instead.
CONNECT_TIMEOUT_SECONDS = 10


def database_url() -> str:
    """Return CRM_DB_URL or fail closed.

    Tracked files ship no password. Copy ``.env.example`` to ``.env`` and set
    a real URL there (or in the process environment).
    """
    dsn = (os.environ.get("CRM_DB_URL") or "").strip()
    if not dsn:
        raise RuntimeError(
            "CRM_DB_URL is required. Copy .env.example to .env and set it. "
            "No database password is shipped in source."
        )
    return dsn


async def connect(dsn: str | None = None) -> asyncpg.Connection:
    """Open a bounded Postgres connection (``CRM_DB_URL`` by default).

    Every CIRM entrypoint uses this instead of ``asyncpg.connect`` directly so
    a stalled database fails in seconds with a clear error rather than hanging
    the MCP tool call, the ingest tap or a promotion cycle.
    """
    return await asyncpg.connect(dsn or database_url(), timeout=CONNECT_TIMEOUT_SECONDS)
