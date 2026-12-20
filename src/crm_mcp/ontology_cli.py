"""CLI for the ontology-shadow integration: `crm-mcp ontology ...`.

Read-only toward the shadow harness: `export` writes redacted digest prose
into the staging corpus directory, `status` reports the integration state.
Nothing here touches the vault, the shadow state, or any chat platform.
"""
from __future__ import annotations

import argparse
import asyncio
import json

from crm_mcp.db import connect


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="crm-mcp ontology",
        description="ontology-shadow integration (T0): taxonomy consumption + corpus export",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    exp = sub.add_parser("export", help="write redacted episode digests for the shadow observer")
    exp.add_argument("--batch", type=int, default=200, help="episodes per export (default 200)")
    exp.add_argument("--out", default="", help="override CIRM_SHADOW_CORPUS_DIR for this run")

    sub.add_parser("status", help="taxonomy + concept-mention coverage snapshot")
    return p


async def _main_async(args: argparse.Namespace) -> int:
    conn = await connect()
    try:
        if args.cmd == "export":
            from pathlib import Path

            from crm_mcp.ontology import export_shadow_corpus

            out_dir = Path(args.out).expanduser() if args.out else None
            result = await export_shadow_corpus(conn, out_dir, batch=args.batch)
            print(json.dumps(result, indent=2, default=str))
            print(
                "Next (human-run, T0): python3 scripts/shadow_observe.py "
                f"--corpus {result['corpus_dir']} --out state/observed.jsonl"
            )
            return 0
        if args.cmd == "status":
            from crm_mcp.ontology import ontology_status

            print(json.dumps(await ontology_status(conn), indent=2, default=str))
            return 0
        return 2
    finally:
        await conn.close()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return asyncio.run(_main_async(args))
    except (RuntimeError, ValueError) as exc:
        print(f"crm-mcp ontology: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
