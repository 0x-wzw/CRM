"""MCP read tools: the CRM surface agents use."""
from dataclasses import dataclass
from typing import Optional

import asyncpg
from mcp.server.mcpserver import MCPServer

from crm_mcp.db import connect

mcp = MCPServer("crm")


@dataclass
class ContactBrief:
    person_id: str
    display_name: str
    org: Optional[str]
    handles: list[dict]
    open_commitments: int
    recent_episode_count: int
    last_interaction: Optional[str]


@mcp.tool()
async def search_contacts(query: str, limit: int = 10) -> list[dict]:
    """
    Search persons by name, org, or handle. FTS on display_name + handle text.
    Returns: [{person_id, display_name, org, handles: [{channel, handle}], last_seen}]
    """
    import json
    conn = await connect()
    try:
        rows = await conn.fetch(
            """
            SELECT p.id, p.display_name, p.org,
                   jsonb_agg(jsonb_build_object('channel', h.channel, 'handle', h.handle)) FILTER (WHERE h.id IS NOT NULL AND h.handle IS NOT NULL) AS handles,
                   MAX(r.ts) AS last_seen
            FROM persons p
            LEFT JOIN handles h ON h.person_id = p.id
            LEFT JOIN raw_messages r ON r.sender_handle = h.handle
            WHERE p.display_name ILIKE $1
               OR p.org ILIKE $1
               OR EXISTS (
                   SELECT 1 FROM handles h2
                   WHERE h2.person_id = p.id AND h2.handle ILIKE $1
               )
            GROUP BY p.id, p.display_name, p.org
            ORDER BY last_seen DESC NULLS LAST
            LIMIT $2
            """,
            f"%{query}%", limit,
        )
        results = []
        for r in rows:
            d = dict(r)
            if d.get("handles") and isinstance(d["handles"], str):
                d["handles"] = json.loads(d["handles"])
            elif d.get("handles") is None:
                d["handles"] = []
            results.append(d)
        return results
    finally:
        await conn.close()


@mcp.tool()
async def get_briefing(person_id: str) -> dict:
    """
    One-shot context assembly for a person:
    identity + handles + relational memories + recent episodes + open commitments + graph neighbors.
    Agents never dump whole histories — this IS the context.
    """
    conn = await connect()
    try:
        # Person + handles
        person = await conn.fetchrow(
            "SELECT id, display_name, org, notes FROM persons WHERE id = $1", person_id
        )
        if not person:
            return {"error": "person_not_found"}

        handles = await conn.fetch(
            "SELECT channel, handle, confidence FROM handles WHERE person_id = $1",
            person_id,
        )

        # Relational memories (verified/stated only, not expired)
        memories = await conn.fetch(
            """
            SELECT content, kind, epistemic, created_at, source_message_ids
            FROM memories
            WHERE person_id = $1
              AND epistemic IN ('verified','stated')
              AND (expires_at IS NULL OR expires_at > now())
            ORDER BY created_at DESC
            LIMIT 20
            """,
            person_id,
        )

        # Recent episodes (last 30 days, max 10)
        episodes = await conn.fetch(
            """
            SELECT id, topic, summary, key_points, started_at, ended_at
            FROM episodes
            WHERE $1::uuid = ANY(participant_ids)
              AND started_at > now() - interval '30 days'
            ORDER BY started_at DESC
            LIMIT 10
            """,
            person_id,
        )

        # Open commitments (both directions)
        commitments = await conn.fetch(
            """
            SELECT id, what, direction, due_date, status, created_at
            FROM commitments
            WHERE owner_person = $1 AND status = 'open'
            ORDER BY due_date NULLS LAST, created_at
            """,
            person_id,
        )

        # Graph neighbors (1 hop). Names are resolved from the node tables.
        from crm_mcp.graph import neighborhood

        hops = await neighborhood(conn, "person", str(person_id), depth=1)
        neighbors = [
            {
                "dst_type": hop["node_type"],
                "dst_id": hop["node_id"],
                "rel": hop["rel"],
                "direction": hop["direction"],
                "display_name": hop["name"],
                "epistemic": hop["epistemic"],
                "edge_id": hop["edge_id"],
            }
            for hop in hops
        ]

        return {
            "identity": dict(person),
            "handles": [dict(h) for h in handles],
            "memories": [dict(m) for m in memories],
            "episodes": [dict(e) for e in episodes],
            "commitments": [dict(c) for c in commitments],
            "neighbors": neighbors,
        }
    finally:
        await conn.close()


@mcp.tool()
async def graph_neighborhood(entity_type: str, entity_id: str, depth: int = 1) -> list[dict]:
    """Bounded knowledge-graph neighborhood for a person, org, or project.

    depth is capped at 2. Returns active edges only, each with relation,
    epistemic status, direction, and the neighbor's name. Inferred edges are
    labeled and are not promotion-eligible.
    """
    from crm_mcp.graph import neighborhood

    conn = await connect()
    try:
        return await neighborhood(conn, entity_type, entity_id, depth=depth)
    finally:
        await conn.close()


@mcp.tool()
async def thread_history(thread_id: str, channel: Optional[str] = None, limit: int = 50) -> list[dict]:
    """
    Raw message ledger for a thread (chronological). For drilling into an episode.
    """
    conn = await connect()
    try:
        if channel:
            rows = await conn.fetch(
                """
                SELECT channel, thread_id, direction, sender_handle, content, ts
                FROM raw_messages
                WHERE thread_id = $1 AND channel = $2
                ORDER BY ts ASC
                LIMIT $3
                """,
                thread_id, channel, limit,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT channel, thread_id, direction, sender_handle, content, ts
                FROM raw_messages
                WHERE thread_id = $1
                ORDER BY ts ASC
                LIMIT $2
                """,
                thread_id, limit,
            )
        return [dict(r) for r in rows]
    finally:
        await conn.close()


@mcp.tool()
async def open_commitments(person_id: Optional[str] = None) -> list[dict]:
    """
    All open commitments (optionally filtered to one person). For radar/follow-up.
    """
    conn = await connect()
    try:
        if person_id:
            rows = await conn.fetch(
                """
                SELECT c.*, p.display_name
                FROM commitments c
                JOIN persons p ON p.id = c.owner_person
                WHERE c.owner_person = $1 AND c.status = 'open'
                ORDER BY c.due_date NULLS LAST, c.created_at
                """,
                person_id,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT c.*, p.display_name
                FROM commitments c
                JOIN persons p ON p.id = c.owner_person
                WHERE c.status = 'open'
                ORDER BY c.due_date NULLS LAST, c.created_at
                """
            )
        return [dict(r) for r in rows]
    finally:
        await conn.close()


@mcp.tool()
async def person_by_handle(channel: str, handle: str) -> Optional[dict]:
    """Resolve a channel handle to its canonical person (if mapped)."""
    conn = await connect()
    try:
        row = await conn.fetchrow(
            """
            SELECT p.id, p.display_name, p.org, h.channel, h.handle, h.confidence
            FROM persons p
            JOIN handles h ON h.person_id = p.id
            WHERE h.channel = $1 AND h.handle = $2
            """,
            channel, handle,
        )
        return dict(row) if row else None
    finally:
        await conn.close()


# --- Task 7: approval-gated write tools -------------------------------------
# Every write below creates a Notion approval card; the actual mutation runs
# only after a HUMAN sets Status=approved and Approved By on that card.

from crm_mcp.writes import (  # noqa: E402  (registered after read tools)
    log_interaction as _log_interaction,
    resolve_commitment as _resolve_commitment,
    merge_persons as _merge_persons,
    correct_memory as _correct_memory,
    finalize_approval as _finalize_approval,
    enrich_contacts as _enrich_contacts,
    export_to_vault as _export_to_vault,
    register_entity as _register_entity,
    assert_edge as _assert_edge,
)


@mcp.tool()
async def log_interaction(
    person_id: str, channel: str, content: str,
    epistemic: str = "stated", retention_class: str = "persistent",
    agent: str = "crm-agent", mode: str = "submit",
    request_id: str = "",
) -> dict:
    """Record a new interaction (memory). Requires human approval in Notion.

    mode='submit' returns approval_required with a Notion page URL + request_id;
    call finalize_approval once a human approves. mode='wait' polls (bounded).
    Pass request_id to replay a submit idempotently.
    """
    return await _log_interaction(
        person_id, channel, content, epistemic=epistemic,
        retention_class=retention_class, agent=agent, mode=mode,
        request_id=request_id or None,
    )


@mcp.tool()
async def resolve_commitment(
    commitment_id: str, status: str, resolution_note: str = "",
    agent: str = "crm-agent", mode: str = "submit",
    request_id: str = "",
) -> dict:
    """Mark a commitment done/cancelled. Requires human approval in Notion.

    Pass request_id to replay a submit idempotently.
    """
    return await _resolve_commitment(
        commitment_id, status, resolution_note=resolution_note,
        agent=agent, mode=mode, request_id=request_id or None,
    )


@mcp.tool()
async def merge_persons(
    source_person_id: str, target_person_id: str,
    agent: str = "crm-agent", mode: str = "submit",
    request_id: str = "",
) -> dict:
    """Merge duplicate person records. Requires human identity-match approval.

    Pass request_id to replay a submit idempotently.
    """
    return await _merge_persons(
        source_person_id, target_person_id, agent=agent, mode=mode,
        request_id=request_id or None,
    )


@mcp.tool()
async def correct_memory(
    memory_id: str, correction: str, epistemic: str = "verified",
    agent: str = "crm-agent", mode: str = "submit",
    request_id: str = "",
) -> dict:
    """Supersede a memory with a correction (never delete). Requires approval.

    Pass request_id to replay a submit idempotently.
    """
    return await _correct_memory(
        memory_id, correction, epistemic=epistemic, agent=agent, mode=mode,
        request_id=request_id or None,
    )


@mcp.tool()
async def enrich_contacts(
    source: str = "all",
    agent: str = "crm-agent",
    mode: str = "submit",
    request_id: str = "",
) -> dict:
    """Stage Google/macOS contacts and submit an approval-gated enrichment plan.

    source: google | macos | all. mode: submit (default) or wait.
    The Notion card contains only IDs/counts — no names, emails or phones.
    Pass request_id to replay a submit idempotently.
    """
    return await _enrich_contacts(source, agent=agent, mode=mode, request_id=request_id or None)


@mcp.tool()
async def export_to_vault(
    person_id: str,
    agent: str = "crm-agent",
    mode: str = "submit",
    request_id: str = "",
) -> dict:
    """Promote curated CIRM facts to one PII-redacted vault note.

    Requires human approval in Notion. The note is rebuilt and hash-verified at
    finalize time; raw ledger, handles and contact values are never exported.
    Pass request_id to replay a submit idempotently.
    """
    return await _export_to_vault(
        person_id, agent=agent, mode=mode, request_id=request_id or None
    )


@mcp.tool()
async def register_entity(
    entity_type: str,
    name: str,
    organization_id: str = "",
    agent: str = "crm-agent",
    mode: str = "submit",
    request_id: str = "",
) -> dict:
    """Register an organization or project. Requires human approval in Notion.

    entity_type: org | project. The approval card carries a name hash, not the name.
    Pass request_id to replay a submit idempotently.
    """
    return await _register_entity(
        entity_type, name, organization_id=organization_id,
        agent=agent, mode=mode, request_id=request_id or None,
    )


@mcp.tool()
async def assert_edge(
    src_type: str,
    src_id: str,
    dst_type: str,
    dst_id: str,
    rel: str,
    epistemic: str = "stated",
    supersedes_edge_id: int = 0,
    source_memory_id: str = "",
    source_episode_id: str = "",
    agent: str = "crm-agent",
    mode: str = "submit",
    request_id: str = "",
) -> dict:
    """Assert a typed graph edge. Requires human approval in Notion.

    rel: works_at | leads | member_of | part_of | knows | introduced_by.
    Pass supersedes_edge_id to correct an edge without deleting it.
    """
    return await _assert_edge(
        src_type, src_id, dst_type, dst_id, rel,
        epistemic=epistemic,
        supersedes_edge_id=supersedes_edge_id,
        source_memory_id=source_memory_id,
        source_episode_id=source_episode_id,
        agent=agent, mode=mode, request_id=request_id or None,
    )


@mcp.tool()
async def person_context(person_id: str) -> dict:
    """Contextual brief: which conversations and entities a person touches.

    Returns episodes touched and entity links (orgs, projects, persons) with
    mention counts and per-episode spread — the relevance layer between the
    ledger and the knowledge graph. IDs and counts only, no message text.
    """
    from crm_mcp.context import person_context as _person_context

    conn = await connect()
    try:
        return await _person_context(conn, person_id)
    finally:
        await conn.close()


@mcp.tool()
async def hidden_links(
    entity_type: str = "",
    entity_id: str = "",
    status: str = "open",
    limit: int = 20,
) -> list[dict]:
    """Relationships found in conversations that are NOT yet in the graph.

    Deterministic proposals with evidence (episode/message ids, channels,
    counts): co-participation, co-mention and co-topic (embedding similarity)
    signals, plus same-identity merge candidates. Nothing is applied
    automatically — submit one via the approval-gated assert_edge /
    merge_persons flow. status: open | submitted | accepted | dismissed.
    """
    from crm_mcp.links import list_candidates

    conn = await connect()
    try:
        return await list_candidates(
            conn, entity_type=entity_type, entity_id=entity_id,
            status=status, limit=limit,
        )
    finally:
        await conn.close()


@mcp.tool()
async def resolve_identity(query: str) -> dict:
    """Resolve a name, email, phone or handle fragment to the one canonical
    person across ALL platforms.

    Returns the cross-platform ID: canonical person, every handle grouped by
    platform (WhatsApp/Telegram/WeChat/Slack/Discord/email), conversation
    corroboration (where the same contact values appear elsewhere), and any
    open identity-merge candidates. Read-only — merging two person rows is a
    separate approval-gated write (merge_persons).
    """
    from crm_mcp.identity import resolve_identity as _resolve

    conn = await connect()
    try:
        return await _resolve(conn, query)
    finally:
        await conn.close()


@mcp.tool()
async def finalize_approval(request_id: str, agent: str = "crm-agent") -> dict:
    """Finalize a previously submitted write after a human approved in Notion."""
    return await _finalize_approval(request_id, agent=agent)


if __name__ == "__main__":
    mcp.run(transport="stdio")