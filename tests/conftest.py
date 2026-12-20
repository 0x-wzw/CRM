"""Shared pytest fixtures: a disposable schema run against the local crm DB."""
import asyncio, os, pathlib, subprocess, sys

import asyncpg
import pytest

ROOT = pathlib.Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
if not os.environ.get("CRM_DB_URL"):
    raise RuntimeError(
        "CRM_DB_URL must be set to run tests. See .env.example. "
        "No database password is embedded in the test suite."
    )

DSN = os.environ["CRM_DB_URL"]


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="session")
async def db():
    conn = await asyncpg.connect(DSN)
    yield conn
    await conn.close()


@pytest.fixture(autouse=True)
async def clean_tables(db):
    """Truncate derived tables between tests; keep schema_migrations."""
    await db.execute("""
        TRUNCATE approvals, sync_state, edges, commitments, memories,
                 episodes, raw_messages, handles, persons,
                 organizations, projects,
                 contact_links, contact_sources, vault_exports,
                 entity_mentions, concept_mentions, link_candidates CASCADE
    """)
    yield
