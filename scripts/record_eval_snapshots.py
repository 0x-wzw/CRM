"""Re-record eval snapshots from the live extraction pipeline.

Usage:  export $(grep -v '^#' .env | xargs); uv run python scripts/record_eval_snapshots.py --live
Requires OPENROUTER_API_KEY. Re-run this whenever an extraction prompt/schema changes,
then commit the updated src/crm_mcp/eval_snapshots.json with the prompt change so the
CI gate (`python -m crm_mcp.eval_harness --gate`) guards the new behavior.
"""
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from crm_mcp.eval_harness import load_fixtures, live_extract  # noqa: E402


async def main() -> int:
    if "--live" not in sys.argv:
        print("Refusing to record without --live (this invokes the real extraction pipeline).")
        return 2
    out = {}
    for fx in load_fixtures():
        commitments, memories, episodes = await live_extract(fx)
        ep = episodes[0] if episodes else None
        out[fx["id"]] = {
            "commitments": [
                {
                    "owner_handle": c.owner_handle, "what": c.what,
                    "direction": c.direction, "due_date": c.due_date.isoformat() if c.due_date else None,
                    "confidence": c.confidence, "source_message_keys": c.source_message_keys,
                }
                for c in commitments
            ],
            "memories": [
                {
                    "person_handle": m.person_handle, "content": m.content,
                    "kind": m.kind, "epistemic": m.epistemic,
                    "retention_class": m.retention_class, "confidence": m.confidence,
                    "source_message_keys": m.source_message_keys,
                }
                for m in memories
            ],
            "episode": (
                {
                    "topic": ep.topic, "summary": ep.summary,
                    "key_points": ep.key_points, "participant_handles": ep.participant_handles,
                }
                if ep else None
            ),
        }
        print(f"recorded {fx['id']}")
    target = ROOT / "src/crm_mcp/eval_snapshots.json"
    target.write_text(json.dumps({
        "_meta": "Recorded live model outputs. Regenerate on prompt changes via scripts/record_eval_snapshots.py --live.",
        "snapshots": out,
    }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
