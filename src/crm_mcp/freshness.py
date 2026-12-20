"""Freshness SLO monitor: canary row in sync_state + missing-ingest alarm.

Pattern (a messaging-bridge staleness alarm):
  * "Connected" is not "working" — never trust the bridge's own status.
  * The one signal that cannot lie is a NEW ROW landing in the DB.
  * A canary row is heartbeated on every ingest; if it stops, the pipeline is broken.
  * Alarm goes to operator agents (CIRM_ALARM_RECIPIENTS), NEVER to the human first.
  * Silence is written down as "unverified" so nobody reads it as "nobody wrote".

Canary contract
---------------
`sync_state` has a reserved row keyed by CANARY_CHANNEL (`__canary__`).
`touch_canary()` is called at the end of every successful ingest; it advances
`canary_at` and `last_ingest`. `check_freshness()` compares canary_at to now and
emits a structured alarm when the age exceeds FRESHNESS_SLO_SECONDS (1 hour).
"""
from __future__ import annotations

import os
from datetime import datetime, timezone, timedelta
from typing import Optional

import asyncpg

CANARY_CHANNEL = "__canary__"
FRESHNESS_SLO_SECONDS = 3600  # 1h: missing ingest = pipeline broken
DEFAULT_ALARM_RECIPIENTS = ("ops-agent",)


def alarm_recipients() -> list[str]:
    """Who receives the alarm (comma list in CIRM_ALARM_RECIPIENTS). Never the human first."""
    raw = os.environ.get("CIRM_ALARM_RECIPIENTS", "")
    names = [n.strip() for n in raw.split(",") if n.strip()]
    return names or list(DEFAULT_ALARM_RECIPIENTS)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def touch_canary(
    conn: asyncpg.Connection,
    last_seen_key: Optional[str] = None,
    now: Optional[datetime] = None,
) -> datetime:
    """Advance the canary heartbeat. Call on every successful ingest."""
    ts = now or _now()
    await conn.execute(
        """
        INSERT INTO sync_state (channel, last_seen_key, last_ingest, canary_at)
        VALUES ($1, $2, $3::timestamptz, $3::timestamptz)
        ON CONFLICT (channel) DO UPDATE SET
            last_seen_key = COALESCE(EXCLUDED.last_seen_key, sync_state.last_seen_key),
            last_ingest   = EXCLUDED.last_ingest,
            canary_at     = EXCLUDED.canary_at
        """,
        CANARY_CHANNEL, last_seen_key, ts,
    )
    return ts


async def touch_ingest(
    conn: asyncpg.Connection,
    channel: str,
    last_seen_key: Optional[str] = None,
    now: Optional[datetime] = None,
) -> None:
    """Record a successful ingest for a channel AND advance the canary."""
    ts = now or _now()
    if channel and channel != CANARY_CHANNEL:
        await conn.execute(
            """
            INSERT INTO sync_state (channel, last_seen_key, last_ingest)
            VALUES ($1, $2, $3::timestamptz)
            ON CONFLICT (channel) DO UPDATE SET
                last_seen_key = COALESCE(EXCLUDED.last_seen_key, sync_state.last_seen_key),
                last_ingest   = EXCLUDED.last_ingest
            """,
            channel, last_seen_key, ts,
        )
    # last_seen_key here is the channel-native key; keep canary key separate
    await touch_canary(conn, f"{channel}:{last_seen_key}" if last_seen_key else channel, ts)


def build_alarm(canary_at: Optional[datetime], age_seconds: float, now: datetime) -> dict:
    """Structured missing-ingest alarm for the operator agents."""
    return {
        "type": "missing_ingest_alarm",
        "severity": "critical" if age_seconds >= 2 * FRESHNESS_SLO_SECONDS else "warning",
        "canary_at": canary_at.isoformat() if canary_at else None,
        "age_seconds": round(age_seconds, 1),
        "slo_seconds": FRESHNESS_SLO_SECONDS,
        "recipients": alarm_recipients(),
        "direct_to_human": False,  # alarm operator agents first, never human first
        "brief_annotation": "unverified",  # silence must never read as "nobody wrote"
        "message": (
            "No ingest heartbeat for "
            f"{age_seconds / 3600:.1f}h (SLO {FRESHNESS_SLO_SECONDS / 3600:.0f}h). "
            "Treat as pipeline broken — check bridge/ingest, do not trust 'connected' status."
        ),
        "generated_at": now.isoformat(),
    }


async def check_freshness(
    conn: asyncpg.Connection,
    max_age_seconds: int = FRESHNESS_SLO_SECONDS,
    now: Optional[datetime] = None,
) -> dict:
    """Check canary age. Returns {fresh, age_seconds, canary_at, alarm}."""
    now = now or _now()
    row = await conn.fetchrow(
        "SELECT canary_at, last_ingest FROM sync_state WHERE channel = $1",
        CANARY_CHANNEL,
    )
    canary_at = row["canary_at"] if row else None
    if canary_at is None:
        return {
            "fresh": False,
            "age_seconds": None,
            "canary_at": None,
            "alarm": build_alarm(None, float(FRESHNESS_SLO_SECONDS * 2), now),
        }
    if canary_at.tzinfo is None:
        canary_at = canary_at.replace(tzinfo=timezone.utc)
    age_seconds = (now - canary_at).total_seconds()
    fresh = age_seconds <= max_age_seconds
    return {
        "fresh": fresh,
        "age_seconds": round(age_seconds, 1),
        "canary_at": canary_at.isoformat(),
        "alarm": None if fresh else build_alarm(canary_at, age_seconds, now),
    }


async def check_freshness_dsn(dsn: Optional[str] = None, **kwargs) -> dict:
    """Convenience: open its own bounded connection (for CLI / alarm job)."""
    from crm_mcp.db import connect, database_url
    dsn = dsn or database_url()
    conn = await connect(dsn)
    try:
        return await check_freshness(conn, **kwargs)
    finally:
        await conn.close()


def main() -> int:
    """CLI entry: exit 1 + print alarm JSON when stale (for alarm-job wiring)."""
    import asyncio
    import json
    result = asyncio.run(check_freshness_dsn())
    print(json.dumps(result, indent=2))
    return 0 if result["fresh"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
