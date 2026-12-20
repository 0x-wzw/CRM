#!/usr/bin/env python3
"""One promotion cycle for launchd. Loads the repo .env; prints the summary."""
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from crm_mcp.compat import ensure_utf8_stdio  # noqa: E402
from crm_mcp.promote import run_promotion_cycle  # noqa: E402

ensure_utf8_stdio()


def main() -> int:
    result = asyncio.run(run_promotion_cycle())
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
