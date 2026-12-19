"""Smoke test: schema applied, vector extension live, ledger append-only unique holds."""
import pytest


async def test_all_9_tables_exist(db):
    rows = await db.fetch(
        "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
    )
    names = {r["table_name"] for r in rows}
    for t in [
        "persons", "handles", "raw_messages", "episodes", "memories",
        "commitments", "edges", "approvals", "sync_state",
        "organizations", "projects",
    ]:
        assert t in names, f"missing table {t}"


async def test_vector_extension(db):
    v = await db.fetchval("SELECT count(*) FROM pg_extension WHERE extname='vector'")
    assert v == 1


async def test_raw_ledger_idempotent(db):
    await db.execute(
        "INSERT INTO raw_messages (channel, thread_id, direction, content, ts, message_key)"
        " VALUES ('whatsapp','t1','in','hello', now(), 'k1')"
    )
    with pytest.raises(Exception):
        await db.execute(
            "INSERT INTO raw_messages (channel, thread_id, direction, content, ts, message_key)"
            " VALUES ('whatsapp','t1','in','hello', now(), 'k1')"
        )


async def test_epistemic_gate(db):
    with pytest.raises(Exception):
        await db.execute(
            "INSERT INTO memories (person_id, content, epistemic)"
            " VALUES (gen_random_uuid(), 'x', 'definitely_true')"
        )
