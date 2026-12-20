#!/usr/bin/env python3
"""Freshness alarm for launchd. Loads the repo .env. Exits 1 when stale."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from crm_mcp.compat import ensure_utf8_stdio  # noqa: E402
from crm_mcp.freshness import main  # noqa: E402

ensure_utf8_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
