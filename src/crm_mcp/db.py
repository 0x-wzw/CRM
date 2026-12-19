"""Database URL lookup. Credentials are never defaulted in source."""
from __future__ import annotations

import os


def database_url() -> str:
    """Return CRM_DB_URL or fail closed.

    Tracked files ship no password. Copy ``.env.example`` to ``.env`` and set
    a real URL there (or in the process environment).
    """
    dsn = (os.environ.get("CRM_DB_URL") or "").strip()
    if not dsn:
        raise RuntimeError(
            "CRM_DB_URL is required. Copy .env.example to .env and set it. "
            "No database password is shipped in source."
        )
    return dsn
