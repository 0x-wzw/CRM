"""`crm-mcp status` — compact operational dashboard for the CRM MCP."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

import asyncpg

from crm_mcp.compat import ensure_utf8_stdio
from crm_mcp.db import connect, database_url
from crm_mcp.freshness import (
    CANARY_CHANNEL,
    FRESHNESS_SLO_SECONDS,
    check_freshness,
)
from crm_mcp.promote import PROMOTION_MARKER_CHANNEL

# Failure modes that mean "environment/DB problem", reported as one clean
# stderr line instead of a traceback: missing CRM_DB_URL, unreachable or
# refusing Postgres, protocol-level errors. (TimeoutError ⊂ OSError on 3.11+.)
_CLEAN_DB_ERRORS: tuple[type[Exception], ...] = (
    RuntimeError, ConnectionError, OSError, asyncpg.PostgresError,
)


def _fail(exc: Exception) -> int:
    print(f"crm-mcp: {exc}", file=sys.stderr)
    return 1


def _fmt(ts) -> str:
    if ts is None:
        return "never"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - ts
    minutes = int(delta.total_seconds() // 60)
    return f"{ts.isoformat()} ({minutes}m ago)" if minutes >= 0 else ts.isoformat()


async def get_status(conn: asyncpg.Connection) -> dict:
    """Assemble the status snapshot from sync_state + commitments."""
    # Last ingest across real channels (exclude reserved marker rows)
    last_ingest = await conn.fetchval(
        "SELECT MAX(last_ingest) FROM sync_state WHERE channel NOT IN ($1, $2)",
        CANARY_CHANNEL, PROMOTION_MARKER_CHANNEL,
    )
    # Canary-based freshness (the alarm signal)
    freshness = await check_freshness(conn)
    # Last promotion cycle
    promo_row = await conn.fetchrow(
        "SELECT last_ingest, last_seen_key FROM sync_state WHERE channel = $1",
        PROMOTION_MARKER_CHANNEL,
    )
    promotion = None
    if promo_row:
        try:
            counts = json.loads(promo_row["last_seen_key"]) if promo_row["last_seen_key"] else {}
        except (TypeError, ValueError):
            counts = {}
        promotion = {"last_cycle": _fmt(promo_row["last_ingest"]), "counts": counts}
    # Open commitments
    open_commitments = await conn.fetchval(
        "SELECT COUNT(*) FROM commitments WHERE status = 'open'"
    )
    return {
        "last_ingest": _fmt(last_ingest),
        "freshness": {
            "fresh": freshness["fresh"],
            "age_seconds": freshness["age_seconds"],
            "canary_at": freshness["canary_at"],
            "slo_seconds": FRESHNESS_SLO_SECONDS,
            "alarm": freshness["alarm"],
        },
        "promotion_cycle": promotion,
        "open_commitments": open_commitments,
    }


async def get_status_dsn(dsn: str | None = None) -> dict:
    conn = await connect(dsn)
    try:
        return await get_status(conn)
    finally:
        await conn.close()


def render(status: dict) -> str:
    f = status["freshness"]
    fresh_label = "FRESH" if f["fresh"] else "STALE — ALARM (missing ingest)"
    lines = [
        "CRM MCP status",
        f"  last ingest       : {status['last_ingest']}",
        f"  canary freshness  : {fresh_label}",
        f"    canary_at       : {f['canary_at'] or 'never'}",
        f"    age / SLO       : {f['age_seconds'] if f['age_seconds'] is not None else 'unknown'} / {f['slo_seconds']}s",
    ]
    promo = status["promotion_cycle"]
    if promo:
        lines.append(f"  promotion cycle   : {promo['last_cycle']}")
        if promo["counts"]:
            lines.append(f"    last counts     : {json.dumps(promo['counts'], default=str)}")
    else:
        lines.append("  promotion cycle   : never")
    lines.append(f"  open commitments  : {status['open_commitments']}")
    if f["alarm"]:
        lines.append(f"  alarm ->          : {', '.join(f['alarm']['recipients'])}")
        lines.append(f"    {f['alarm']['message']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import asyncio
    ensure_utf8_stdio()
    if argv is None:
        argv = sys.argv[1:]
    argv = list(argv)
    if argv and argv[0] == "contacts":
        from crm_mcp.contacts_cli import main as contacts_main
        return contacts_main(argv[1:])
    if argv and argv[0] == "links":
        from crm_mcp.links_cli import main as links_main
        return links_main(argv[1:])
    if argv and argv[0] == "identity":
        import asyncio
        import json as _json

        from crm_mcp.db import connect
        from crm_mcp.identity import resolve_identity

        q = argv[1] if len(argv) > 1 else ""

        async def _run() -> int:
            conn = await connect()
            try:
                result = await resolve_identity(conn, q)
            finally:
                await conn.close()
            print(_json.dumps(result, indent=2, default=str))
            return 0 if result.get("resolved") else 1

        ensure_utf8_stdio()
        return asyncio.run(_run())
    if argv and argv[0] == "ontology":
        from crm_mcp.ontology_cli import main as ontology_main
        return ontology_main(argv[1:])
    if argv and argv[0] == "finalize":
        if len(argv) < 2 or not argv[1].strip():
            print("usage: crm-mcp finalize <request-id>", file=sys.stderr)
            return 2
        from crm_mcp.writes import finalize_approval
        try:
            result = asyncio.run(finalize_approval(argv[1]))
        except _CLEAN_DB_ERRORS as exc:
            return _fail(exc)
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("status") != "error" else 1
    if argv and argv[0] == "promote":
        from crm_mcp.promote import run_promotion_cycle
        try:
            result = asyncio.run(run_promotion_cycle())
        except _CLEAN_DB_ERRORS as exc:
            return _fail(exc)
        print(json.dumps(result, indent=2, default=str))
        return 0
    if argv and argv[0] == "schema-check":
        from crm_mcp.schema_v2 import schema_report

        async def _report() -> dict:
            conn = await connect(database_url())
            try:
                return await schema_report(conn)
            finally:
                await conn.close()

        try:
            report = asyncio.run(_report())
        except _CLEAN_DB_ERRORS as exc:
            return _fail(exc)
        print(json.dumps(report, indent=2, default=str))
        return 0 if report["conformant"] else 1
    try:
        status = asyncio.run(get_status_dsn())
    except _CLEAN_DB_ERRORS as exc:
        return _fail(exc)
    print(json.dumps(status, indent=2, default=str) if "--json" in argv else render(status))
    # status is informational; freshness alarms are delivered by the alarm job.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
