"""Tests for promotion & retention engine."""
import datetime
from unittest.mock import AsyncMock, patch
import pytest

from crm_mcp.extract import ExtractedEpisode
from crm_mcp.promote import (
    promote_raw_to_episodes,
    promote_episodic_to_relational,
    extract_and_store_commitments,
    retention_sweep,
    _resolve_or_create_person,
)


@pytest.mark.asyncio
async def test_resolve_or_create_person_new(db):
    pid = await _resolve_or_create_person(db, "new@handle.com")
    assert pid
    # Verify person + handle created
    person = await db.fetchrow("SELECT id, display_name FROM persons WHERE id = $1", pid)
    assert person["display_name"] == "new@handle.com"
    handle = await db.fetchrow("SELECT handle FROM handles WHERE person_id = $1", pid)
    assert handle["handle"] == "new@handle.com"


@pytest.mark.asyncio
async def test_resolve_or_create_person_existing(db):
    # Pre-create
    existing_pid = await db.fetchval(
        "INSERT INTO persons (display_name) VALUES ($1) RETURNING id", "Existing"
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1, 'email', 'existing@test.com')",
        existing_pid
    )
    # Should resolve to existing
    pid = await _resolve_or_create_person(db, "existing@test.com")
    assert pid == existing_pid


@pytest.mark.asyncio
async def test_promote_raw_to_episodes_empty(db):
    # No raw messages → 0
    count = await promote_raw_to_episodes(db, batch_size=10)
    assert count == 0


@pytest.mark.asyncio
async def test_retention_sweep(db):
    # Create test memories with different classes/dates
    pid = await db.fetchval("INSERT INTO persons (display_name) VALUES ($1) RETURNING id", "Test")
    now = datetime.datetime.now(datetime.timezone.utc)
    old = now - datetime.timedelta(days=100)
    recent = now - datetime.timedelta(days=10)

    # Casual old → should expire
    await db.execute(
        """INSERT INTO memories (person_id, content, epistemic, retention_class, expires_at, created_at)
           VALUES ($1, 'old casual', 'stated', 'casual', $2, $3)""",
        pid, old, old
    )
    # Casual recent → should NOT expire
    await db.execute(
        """INSERT INTO memories (person_id, content, epistemic, retention_class, expires_at, created_at)
           VALUES ($1, 'recent casual', 'stated', 'casual', $2, $3)""",
        pid, now + datetime.timedelta(days=10), recent
    )
    # Inferred old → should expire
    await db.execute(
        """INSERT INTO memories (person_id, content, epistemic, retention_class, created_at)
           VALUES ($1, 'old inferred', 'inferred', 'persistent', $2)""",
        pid, old
    )
    # Inferred recent → should NOT expire
    await db.execute(
        """INSERT INTO memories (person_id, content, epistemic, retention_class, created_at)
           VALUES ($1, 'recent inferred', 'inferred', 'persistent', $2)""",
        pid, recent
    )

    result = await retention_sweep(db)
    # Check updates
    casual_old = await db.fetchval(
        "SELECT epistemic FROM memories WHERE content = 'old casual'"
    )
    casual_recent = await db.fetchval(
        "SELECT epistemic FROM memories WHERE content = 'recent casual'"
    )
    inferred_old = await db.fetchval(
        "SELECT epistemic FROM memories WHERE content = 'old inferred'"
    )
    inferred_recent = await db.fetchval(
        "SELECT epistemic FROM memories WHERE content = 'recent inferred'"
    )

    assert casual_old == "expired"  # expired
    assert casual_recent == "stated"  # not expired
    assert inferred_old == "expired"  # expired
    assert inferred_recent == "inferred"  # not expired


@pytest.mark.asyncio
async def test_episode_participants_resolve_known_handles_only(db):
    pid = await db.fetchval(
        "INSERT INTO persons (display_name) VALUES ('Known') RETURNING id"
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'email','known@x')",
        pid,
    )
    old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=3)
    await db.execute(
        """INSERT INTO raw_messages
           (channel, thread_id, direction, sender_handle, content, ts, message_key)
           VALUES ('email','t','in','known@x','hello', $1, 'k-ep')""",
        old,
    )
    episode = ExtractedEpisode(
        topic="topic", summary="sum", key_points=["a"],
        participant_handles=["known@x", "unknown@x"],
        started_at=old, ended_at=old,
    )

    async def fake(_msgs):
        return [episode]

    with patch("crm_mcp.promote.group_into_episodes", fake):
        created = await promote_raw_to_episodes(db)
    assert created == 1
    ids = await db.fetchval("SELECT participant_ids FROM episodes")
    assert list(ids) == [pid]