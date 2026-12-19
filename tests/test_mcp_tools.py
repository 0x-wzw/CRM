"""Tests for MCP read tools."""
import pytest
from crm_mcp.mcp_server import (
    search_contacts,
    get_briefing,
    thread_history,
    open_commitments,
    person_by_handle,
)


@pytest.mark.asyncio
async def test_search_contacts_by_name(db):
    await db.execute(
        "INSERT INTO persons (id, display_name, org) VALUES "
        "('11111111-1111-1111-1111-111111111111', 'Alice Chen', 'Acme Corp'),"
        "('22222222-2222-2222-2222-222222222222', 'Bob Lee', 'Beta Inc')"
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES "
        "('11111111-1111-1111-1111-111111111111', 'whatsapp', '123@c.us'),"
        "('22222222-2222-2222-2222-222222222222', 'telegram', '@bob')"
    )

    res = await search_contacts("alice", 10)
    assert len(res) == 1
    assert res[0]["display_name"] == "Alice Chen"
    assert any(h["handle"] == "123@c.us" for h in res[0]["handles"])


@pytest.mark.asyncio
async def test_search_contacts_by_handle(db):
    await db.execute(
        "INSERT INTO persons (id, display_name) VALUES "
        "('33333333-3333-3333-3333-333333333333', 'Carol')"
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES "
        "('33333333-3333-3333-3333-333333333333', 'email', 'carol@example.com')"
    )

    res = await search_contacts("carol@example.com", 10)
    assert len(res) == 1
    assert res[0]["display_name"] == "Carol"


@pytest.mark.asyncio
async def test_get_briefing_assembles_all_layers(db):
    pid = "44444444-4444-4444-4444-444444444444"
    await db.execute(
        "INSERT INTO persons (id, display_name, org) VALUES "
        "($1, 'Dana', 'Delta LLC')", pid
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES "
        "($1, 'whatsapp', 'dana@c.us')", pid
    )
    await db.execute(
        """
        INSERT INTO memories (person_id, content, kind, epistemic, expires_at)
        VALUES ($1, 'Prefers morning calls', 'relational', 'verified', NULL)
        """, pid
    )
    await db.execute(
        """
        INSERT INTO episodes (participant_ids, topic, summary, source_message_ids)
        VALUES (ARRAY[$1]::uuid[], 'pricing', 'Discussed Q4 rates', ARRAY[]::bigint[])
        """, pid
    )
    await db.execute(
        """
        INSERT INTO commitments (owner_person, what, direction, status)
        VALUES ($1, 'Send proposal by Friday', 'we_owe', 'open')
        """, pid
    )
    await db.execute(
        """
        INSERT INTO organizations (id, name)
        VALUES ('55555555-5555-5555-5555-555555555555', 'Delta LLC')
        """
    )
    await db.execute(
        """
        INSERT INTO edges (src_type, src_id, dst_type, dst_id, rel)
        VALUES ('person', $1, 'org', '55555555-5555-5555-5555-555555555555', 'works_at')
        """, pid
    )

    brief = await get_briefing(pid)
    assert brief["identity"]["display_name"] == "Dana"
    assert len(brief["handles"]) == 1
    assert len(brief["memories"]) == 1
    assert brief["memories"][0]["content"] == "Prefers morning calls"
    assert len(brief["episodes"]) == 1
    assert len(brief["commitments"]) == 1
    assert len(brief["neighbors"]) == 1


@pytest.mark.asyncio
async def test_thread_history_chronological(db):
    pid = "66666666-6666-6666-6666-666666666666"
    tid = "thread_123"
    await db.execute(
        "INSERT INTO persons (id, display_name) VALUES ($1, 'Eve')", pid
    )
    import datetime
    now = datetime.datetime(2026, 1, 15, 10, 0, 0, tzinfo=datetime.timezone.utc)
    await db.execute(
        """
        INSERT INTO raw_messages (channel, thread_id, direction, sender_handle, content, ts, message_key)
        VALUES ('whatsapp', $1, 'in', 'eve@c.us', 'first', $2, 'k1'),
               ('whatsapp', $1, 'out', 'me', 'second', $3, 'k2')
        """, tid, now, now
    )

    history = await thread_history(tid, "whatsapp", 10)
    assert len(history) == 2
    assert history[0]["content"] == "first"
    assert history[1]["content"] == "second"


@pytest.mark.asyncio
async def test_open_commitments_filter(db):
    p1 = "77777777-7777-7777-7777-777777777777"
    p2 = "88888888-8888-8888-8888-888888888888"
    await db.execute(
        "INSERT INTO persons (id, display_name) VALUES ($1, 'Frank'), ($2, 'Grace')", p1, p2
    )
    await db.execute(
        """
        INSERT INTO commitments (owner_person, what, direction, status)
        VALUES ($1, 'Task A', 'they_owe', 'open'),
               ($1, 'Task B', 'we_owe', 'done'),
               ($2, 'Task C', 'they_owe', 'open')
        """, p1, p2
    )

    all_open = await open_commitments()
    assert len(all_open) == 2
    p1_open = await open_commitments(p1)
    assert len(p1_open) == 1
    assert p1_open[0]["what"] == "Task A"


@pytest.mark.asyncio
async def test_person_by_handle(db):
    pid = "99999999-9999-9999-9999-999999999999"
    await db.execute(
        "INSERT INTO persons (id, display_name, org) VALUES ($1, 'Hank', 'Hotel Inc')", pid
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES "
        "($1, 'telegram', '@hank'), ($1, 'email', 'hank@hotel.com')", pid
    )

    tg = await person_by_handle("telegram", "@hank")
    assert tg["display_name"] == "Hank"
    em = await person_by_handle("email", "hank@hotel.com")
    assert em["org"] == "Hotel Inc"
    missing = await person_by_handle("whatsapp", "unknown")
    assert missing is None