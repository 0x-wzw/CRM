"""Stdio entrypoint for any MCP client: load the project's .env, then serve.

Keeps CRM_DB_URL (and any future CRM secrets) inside this project's .env
instead of duplicating them into the MCP client's config. Run with:
    PYTHONPATH=<project>/src <venv-python> scripts/cirm_stdio.py
"""
import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(PROJECT / ".env", override=False)

from crm_mcp.mcp_server import mcp  # noqa: E402

if __name__ == "__main__":
    mcp.run(transport="stdio")
