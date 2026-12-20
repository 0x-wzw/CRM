"""CLI for the contextual layer: `crm-mcp links ...`.

Hidden links are proposals only. `links accept` routes through the existing
approval-gated write flow (Notion card, human decides); nothing here writes
to the graph or to any chat platform.
"""
from __future__ import annotations

import argparse
import asyncio
import json

import asyncpg

from crm_mcp.db import connect, database_url


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="crm-mcp links",
                                description="Hidden-link candidates (proposals, never auto-applied)")
    sub = p.add_subparsers(dest="cmd", required=True)

    infer = sub.add_parser("infer", help="scan conversations and propose hidden links")
    infer.add_argument("--batch", type=int, default=50,
                       help="episodes to contextualise per run (default 50)")

    lst = sub.add_parser("list", help="list candidates (default status=open)")
    lst.add_argument("--entity-type", choices=["person", "org", "project"], default="")
    lst.add_argument("--entity-id", default="")
    lst.add_argument("--status", default="open",
                     choices=["open", "submitted", "accepted", "dismissed"])
    lst.add_argument("--limit", type=int, default=20)

    acc = sub.add_parser("accept", help="submit an approval-gated edge/merge for a candidate")
    acc.add_argument("candidate_id", type=int)
    acc.add_argument("--agent", default="crm-agent")

    dis = sub.add_parser("dismiss", help="dismiss a candidate (row is kept, never deleted)")
    dis.add_argument("candidate_id", type=int)

    sub.add_parser("reconcile", help="sync submitted candidates with approval outcomes")
    sub.add_parser("overview", help="contextual-layer coverage snapshot")
    return p


async def _load_candidate(conn: asyncpg.Connection, candidate_id: int) -> asyncpg.Record:
    row = await conn.fetchrow("SELECT * FROM link_candidates WHERE id=$1", candidate_id)
    if not row:
        raise ValueError(f"candidate {candidate_id} not found")
    return row


async def _accept(conn: asyncpg.Connection, candidate_id: int, agent: str) -> dict:
    """Submit the candidate through the approval-gated write flow."""
    from crm_mcp.writes import assert_edge as _assert_edge
    from crm_mcp.writes import merge_persons as _merge_persons

    row = await _load_candidate(conn, candidate_id)
    if row["status"] == "submitted":
        return {"candidate_id": candidate_id, "status": "submitted",
                "request_id": row["request_id"],
                "message": "already awaiting approval"}
    if row["status"] != "open":
        raise ValueError(f"candidate {candidate_id} is {row['status']}; only open candidates can be accepted")

    evidence = row["evidence"] or {}
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            evidence = {}
    episode_ids = [str(e) for e in (evidence.get("episode_ids") or []) if e]
    source_episode_id = episode_ids[0] if episode_ids else ""

    if row["rel"] == "merge_person":
        result = await _merge_persons(
            row["src_id"], row["dst_id"], agent=agent, mode="submit",
        )
    else:
        result = await _assert_edge(
            row["src_type"], row["src_id"], row["dst_type"], row["dst_id"], row["rel"],
            epistemic="inferred", source_episode_id=source_episode_id,
            agent=agent, mode="submit",
        )
    request_id = result.get("request_id") if isinstance(result, dict) else None
    if not request_id:
        return {"candidate_id": candidate_id, "status": row["status"], "result": result}
    await conn.execute(
        """UPDATE link_candidates SET status='submitted', request_id=$2, updated_at=now()
           WHERE id=$1""",
        candidate_id, request_id,
    )
    return {
        "candidate_id": candidate_id,
        "status": "submitted",
        "request_id": request_id,
        "approval_url": result.get("approval_url"),
        "message": "approval card created; a human must approve before the link is applied",
    }


async def _main_async(args: argparse.Namespace) -> int:
    conn = await connect()
    try:
        if args.cmd == "infer":
            from crm_mcp.context import build_context
            from crm_mcp.links import infer_hidden_links

            context = await build_context(conn, batch_size=args.batch)
            links = await infer_hidden_links(conn)
            print(json.dumps({"context": context, "hidden_links": links},
                             indent=2, default=str))
            return 0
        if args.cmd == "list":
            from crm_mcp.links import list_candidates

            rows = await list_candidates(
                conn, entity_type=args.entity_type, entity_id=args.entity_id,
                status=args.status, limit=args.limit,
            )
            print(json.dumps(rows, indent=2, default=str))
            return 0
        if args.cmd == "accept":
            result = await _accept(conn, args.candidate_id, args.agent)
            print(json.dumps(result, indent=2, default=str))
            return 0
        if args.cmd == "dismiss":
            from crm_mcp.links import dismiss_candidate

            ok = await dismiss_candidate(conn, args.candidate_id)
            print(json.dumps({"candidate_id": args.candidate_id,
                              "dismissed": ok}, indent=2, default=str))
            return 0 if ok else 1
        if args.cmd == "reconcile":
            from crm_mcp.links import reconcile_candidates

            print(json.dumps(await reconcile_candidates(conn), indent=2, default=str))
            return 0
        if args.cmd == "overview":
            from crm_mcp.context import context_overview

            print(json.dumps(await context_overview(conn), indent=2, default=str))
            return 0
        return 2
    finally:
        await conn.close()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return asyncio.run(_main_async(args))
    except ValueError as exc:
        print(f"crm-mcp links: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
