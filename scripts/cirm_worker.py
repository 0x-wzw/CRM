#!/usr/bin/env python3
"""Background scheduler for container deployments (replaces launchd/cron).

Every CIRM_WORKER_INTERVAL_SECONDS (default 3600) it runs one promotion cycle
and one freshness check, and prints one JSON line per result. A stale canary
is printed with "event": "missing_ingest_alarm" for your log shipper or
alert router; the worker keeps running. A failed step is logged with its
traceback and retried on the next tick, never swallowed.

    python scripts/cirm_worker.py            # loop until SIGTERM/SIGINT
    python scripts/cirm_worker.py --once     # one tick; exit 1 if a step failed or ingest is stale
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from crm_mcp.compat import ensure_utf8_stdio  # noqa: E402
from crm_mcp.freshness import check_freshness_dsn  # noqa: E402
from crm_mcp.promote import run_promotion_cycle  # noqa: E402

ensure_utf8_stdio()


def _emit(event: str, **fields) -> None:
    record = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
    print(json.dumps(record, default=str), flush=True)


async def tick(stale_is_failure: bool = False) -> bool:
    """Run one promotion cycle and one freshness check.

    True if both ran; with stale_is_failure, a stale canary also counts as a
    failure (matching `python -m crm_mcp.freshness`, which exits 1 when stale).
    """
    ok = True
    try:
        _emit("promotion_cycle", result=await run_promotion_cycle())
    except Exception:
        ok = False
        _emit("promotion_failed", error=traceback.format_exc())
    try:
        fresh = await check_freshness_dsn()
        if fresh["fresh"]:
            _emit("freshness_ok", age_seconds=fresh.get("age_seconds"))
        else:
            _emit("missing_ingest_alarm", alarm=fresh.get("alarm"))
            if stale_is_failure:
                ok = False
    except Exception:
        ok = False
        _emit("freshness_failed", error=traceback.format_exc())
    return ok


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> bool:
    """Register SIGTERM/SIGINT → stop.set(). Returns False when the loop does
    not support add_signal_handler (Windows Proactor): the caller then gets a
    legacy signal.signal() fallback so Ctrl+C / taskkill still stop cleanly."""
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        return True
    except NotImplementedError:
        def _stop(*_: object) -> None:
            stop.set()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _stop)
            except (OSError, ValueError):
                pass  # e.g. not in the main thread
        return False


async def run(interval: int, once: bool) -> int:
    if once:
        return 0 if await tick(stale_is_failure=True) else 1
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    _install_signal_handlers(loop, stop)
    _emit("worker_started", interval_seconds=interval)
    while not stop.is_set():
        await tick()
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
    _emit("worker_stopped")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CIRM promotion + freshness scheduler")
    parser.add_argument("--once", action="store_true", help="run one tick and exit")
    parser.add_argument("--interval", type=int,
                        default=int(os.environ.get("CIRM_WORKER_INTERVAL_SECONDS", "3600")))
    args = parser.parse_args(argv)
    if args.interval < 60:
        parser.error("interval must be at least 60 seconds")
    return asyncio.run(run(args.interval, args.once))


if __name__ == "__main__":
    raise SystemExit(main())
