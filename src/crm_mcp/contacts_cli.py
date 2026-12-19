"""CLI for contact enrichment.

`crm-mcp contacts preview --source google|macos|all` stages local records and
prints the proposed links (IDs only — no raw contact values).
`crm-mcp contacts enrich --source google|macos|all [--mode submit|wait]`
submits an approval-gated CIRM write.
"""
from __future__ import annotations

import argparse
import asyncio
import json

import asyncpg

from crm_mcp.db import database_url


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="crm-mcp contacts")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("preview", "enrich", "export"):
        s = sub.add_parser(name)
        if name != "export":
            s.add_argument("--source", choices=("google", "macos", "all"), default="all")
        if name == "export":
            s.add_argument("--person-id", required=True)
        if name in ("enrich", "export"):
            s.add_argument("--mode", choices=("submit", "wait"), default="submit")
            s.add_argument("--request-id")
    return p


async def _preview(source: str) -> dict:
    from crm_mcp.contacts import build_plan, load_source, stage_records

    records = await asyncio.to_thread(load_source, source)
    conn = await asyncpg.connect(database_url())
    try:
        staged = await stage_records(conn, source, records)
        plan = await build_plan(conn, source if source != "all" else None)
        return {"source": source, "staged": staged,
                "candidates": len(plan["candidates"]), "skipped": len(plan["skipped"]),
                "proposals": plan["candidates"]}
    finally:
        await conn.close()


async def _enrich(source: str, mode: str, request_id: str | None) -> dict:
    from crm_mcp.writes import enrich_contacts

    return await enrich_contacts(source, mode=mode, request_id=request_id)


async def _export(person_id: str, mode: str, request_id: str | None) -> dict:
    from crm_mcp.writes import export_to_vault

    return await export_to_vault(person_id, mode=mode, request_id=request_id)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "preview":
        result = asyncio.run(_preview(args.source))
    elif args.command == "enrich":
        result = asyncio.run(_enrich(args.source, args.mode, args.request_id))
    else:
        result = asyncio.run(_export(args.person_id, args.mode, args.request_id))
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
