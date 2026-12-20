"""Promotion & retention engine: raw → episodic → relational → action."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Optional

import asyncpg

from crm_mcp.db import connect
from crm_mcp.extract import (
    group_into_episodes,
    extract_commitments,
    extract_memories,
)

# Contextual layer: every promotion cycle also contextualises new episodes
# (mentions + embeddings) and refreshes hidden-link candidates.
from crm_mcp.context import build_context
from crm_mcp.links import infer_hidden_links, reconcile_candidates

PROMOTION_MARKER_CHANNEL = "__promotion__"


def _utcnow() -> datetime:
    """UTC now. All TIMESTAMPTZ math must use UTC — naive local ``datetime.now()``
    shifts eligibility and retention windows by the host's UTC offset."""
    return datetime.now(timezone.utc)


async def _record_promotion_cycle(conn: asyncpg.Connection, results: dict) -> None:
    """Persist the last promotion-cycle timestamp + counts in sync_state."""
    await conn.execute(
        """
        INSERT INTO sync_state (channel, last_ingest, last_seen_key)
        VALUES ($1, now(), $2)
        ON CONFLICT (channel) DO UPDATE SET
            last_ingest = now(), last_seen_key = EXCLUDED.last_seen_key
        """,
        PROMOTION_MARKER_CHANNEL, json.dumps(results, default=str),
    )


# --- Promotion rules ---

# Raw messages older than this are eligible for episode grouping
EPISODE_ELIGIBILITY_HOURS = 24

# Memories with these epistemic statuses are promotion-eligible
PROMOTION_ELIGIBLE_EPISTEMIC = {"verified", "stated"}

# Retention TTLs by class
RETENTION_TTL = {
    "casual": timedelta(days=90),
    "persistent": None,  # no expiry
    "until_resolved": None,  # expires when commitment resolved
}


async def promote_raw_to_episodes(conn: asyncpg.Connection, batch_size: int = 50) -> int:
    """
    Group raw messages into episodes.
    Only processes messages not yet linked to an episode.
    """
    # Find raw messages without episode_id, older than eligibility window
    cutoff = _utcnow() - timedelta(hours=EPISODE_ELIGIBILITY_HOURS)
    rows = await conn.fetch(
        """
        SELECT id, channel, thread_id, direction, sender_handle, content, ts, message_key
        FROM raw_messages
        WHERE ts < $1
          AND id NOT IN (SELECT unnest(source_message_ids) FROM episodes WHERE source_message_ids IS NOT NULL)
        ORDER BY ts ASC
        LIMIT $2
        """,
        cutoff, batch_size,
    )
    if not rows:
        return 0

    # Convert to dicts for extraction
    msgs = [dict(r) for r in rows]
    episodes = await group_into_episodes(msgs)

    created = 0
    for ep in episodes:
        source_ids = [m["id"] for m in msgs if m["sender_handle"] in ep.participant_handles]
        if not source_ids:
            continue
        try:
            participant_ids = await _participant_ids(conn, ep.participant_handles)
            await conn.execute(
                """
                INSERT INTO episodes (participant_ids, topic, summary, key_points, source_message_ids, started_at, ended_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                participant_ids,
                ep.topic, ep.summary, json.dumps(ep.key_points), source_ids,
                ep.started_at, ep.ended_at,
            )
            created += 1
        except Exception as e:
            print(f"Episode insert failed: {e}")
    return created


async def promote_episodic_to_relational(conn: asyncpg.Connection, batch_size: int = 50) -> int:
    """
    Extract memories from episodes and promote to relational layer.
    Only processes episodes not yet processed for memories.
    """
    # Find episodes without linked memories (using source_message_ids as marker)
    rows = await conn.fetch(
        """
        SELECT id, participant_ids, topic, summary, key_points, source_message_ids
        FROM episodes
        WHERE id NOT IN (SELECT DISTINCT episode_id FROM memories WHERE episode_id IS NOT NULL)
        LIMIT $1
        """,
        batch_size,
    )
    if not rows:
        return 0

    created = 0
    for ep in rows:
        # Fetch raw messages for this episode
        source_ids = ep["source_message_ids"] or []
        if not source_ids:
            continue
        raw_msgs = await conn.fetch(
            "SELECT * FROM raw_messages WHERE id = ANY($1) ORDER BY ts", source_ids
        )
        msgs = [dict(r) for r in raw_msgs]

        # Extract memories
        memories = await extract_memories(msgs)

        for mem in memories:
            # Only promote if epistemic is eligible
            if mem.epistemic not in PROMOTION_ELIGIBLE_EPISTEMIC:
                continue
            # Resolve person_handle to person_id (placeholder: create if not exists)
            person_id = await _resolve_or_create_person(conn, mem.person_handle)
            if not person_id:
                continue
            # Calculate expiry
            expires_at = None
            if mem.retention_class in RETENTION_TTL and RETENTION_TTL[mem.retention_class]:
                expires_at = _utcnow() + RETENTION_TTL[mem.retention_class]

            try:
                await conn.execute(
                    """
                    INSERT INTO memories (person_id, content, kind, epistemic, retention_class, expires_at, source_message_ids, episode_id)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                    """,
                    person_id, mem.content, mem.kind, mem.epistemic,
                    mem.retention_class, expires_at, mem.source_message_ids, ep["id"],
                )
                created += 1
            except Exception as e:
                print(f"Memory insert failed: {e}")
    return created


async def extract_and_store_commitments(conn: asyncpg.Connection, batch_size: int = 50) -> int:
    """Extract commitments from recent raw messages and store."""
    # Process recent raw messages (last 7 days) not yet processed for commitments
    cutoff = _utcnow() - timedelta(days=7)
    rows = await conn.fetch(
        """
        SELECT id, channel, thread_id, direction, sender_handle, content, ts, message_key
        FROM raw_messages
        WHERE ts > $1
          AND id NOT IN (SELECT unnest(source_message_ids) FROM commitments WHERE source_message_ids IS NOT NULL)
        ORDER BY ts ASC
        LIMIT $2
        """,
        cutoff, batch_size,
    )
    if not rows:
        return 0

    msgs = [dict(r) for r in rows]
    commitments = await extract_commitments(msgs)

    created = 0
    for c in commitments:
        if c.confidence < 0.7:
            continue
        # Resolve owner_handle to person_id
        owner_id = await _resolve_or_create_person(conn, c.owner_handle)
        if not owner_id:
            continue
        try:
            await conn.execute(
                """
                INSERT INTO commitments (owner_person, what, direction, due_date, status, source_message_ids)
                VALUES ($1, $2, $3, $4, 'open', $5)
                """,
                owner_id, c.what, c.direction, c.due_date, c.source_message_keys,
            )
            created += 1
        except Exception as e:
            print(f"Commitment insert failed: {e}")
    return created


async def _participant_ids(conn: asyncpg.Connection, handles: list[str]) -> list:
    """Resolve known handles to person ids. Unknown handles are omitted.

    Episode promotion does not auto-create people; memory and commitment
    promotion already do that when a fact is actually extracted.
    """
    ids = []
    for handle in handles or []:
        if not handle:
            continue
        row = await conn.fetchrow(
            """SELECT p.id FROM persons p
               JOIN handles h ON h.person_id = p.id
               WHERE h.handle = $1 AND p.merged_into IS NULL""",
            handle,
        )
        if row and row["id"] not in ids:
            ids.append(row["id"])
    return ids


async def _resolve_or_create_person(conn: asyncpg.Connection, handle: str) -> Optional[str]:
    """Resolve a handle to person_id, or create a placeholder person."""
    # Try exact handle match
    row = await conn.fetchrow(
        "SELECT p.id FROM persons p JOIN handles h ON h.person_id = p.id WHERE h.handle = $1", handle
    )
    if row:
        return row["id"]
    # Create placeholder person
    new_id = await conn.fetchval(
        "INSERT INTO persons (display_name, notes) VALUES ($1, $2) RETURNING id",
        handle, f"Auto-created from handle {handle}"
    )
    # Add handle mapping
    await conn.execute(
        "INSERT INTO handles (person_id, channel, handle, confidence) VALUES ($1, $2, $3, 0.5)",
        new_id, "unknown", handle
    )
    return new_id


async def retention_sweep(conn: asyncpg.Connection) -> dict:
    """Expire memories past their TTL. Returns counts."""
    # Casual memories past expiry → mark expired
    expired_mem = await conn.execute(
        "UPDATE memories SET epistemic = 'expired' WHERE retention_class = 'casual' AND expires_at IS NOT NULL AND expires_at < now()"
    )
    # Inferred memories past 30d without confirmation → expire
    inferred_cutoff = _utcnow() - timedelta(days=30)
    expired_inf = await conn.execute(
        "UPDATE memories SET epistemic = 'expired' WHERE epistemic = 'inferred' AND created_at < $1",
        inferred_cutoff,
    )
    # Temporary memories past 7d → mark expired
    temp_cutoff = _utcnow() - timedelta(days=7)
    expired_temp = await conn.execute(
        "UPDATE memories SET epistemic = 'expired' WHERE epistemic = 'temporary' AND created_at < $1",
        temp_cutoff,
    )
    return {
        "casual_expired": expired_mem,
        "inferred_expired": expired_inf,
        "temporary_expired": expired_temp,
    }


async def run_promotion_cycle() -> dict:
    """Run one full promotion cycle. Called by the scheduler (launchd/systemd/worker)."""
    conn = await connect()
    try:
        results = {
            "episodes_created": await promote_raw_to_episodes(conn),
            "memories_promoted": await promote_episodic_to_relational(conn),
            "commitments_extracted": await extract_and_store_commitments(conn),
            "retention": await retention_sweep(conn),
            # Schema v2: persons.vault_created = earliest real message date.
            "persons_dated": await conn.fetchval("SELECT cirm_v2_refresh_person_created()"),
            # Contextual layer (v0.8.0): mentions + embeddings, then hidden links.
            "context": await build_context(conn),
            "hidden_links": await infer_hidden_links(conn),
            "reconciled_links": await reconcile_candidates(conn),
        }
        await _record_promotion_cycle(conn, results)
        return results
    finally:
        await conn.close()