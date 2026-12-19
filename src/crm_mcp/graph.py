"""Knowledge graph for CIRM: people, organizations, projects, and typed edges.

The graph is relationship memory, not a second semantic store. Edges carry a
closed relation, an epistemic status, and optional source ids. They do not
carry raw message text. Corrections supersede; they never delete.
"""
from __future__ import annotations

from typing import Any, Optional

import asyncpg

NODE_TYPES = frozenset({"person", "org", "project"})
EPISTEMIC = frozenset({"verified", "stated", "inferred"})

# (src_type, dst_type) pairs allowed for each relation.
RELATIONS: dict[str, frozenset[tuple[str, str]]] = {
    "works_at": frozenset({("person", "org")}),
    "leads": frozenset({("person", "project")}),
    "member_of": frozenset({("person", "org"), ("person", "project")}),
    "part_of": frozenset({("project", "org")}),
    "knows": frozenset({("person", "person")}),
    "introduced_by": frozenset({("person", "person")}),
}

_HOP_LIMIT = 50


def validate_relation(
    src_type: str,
    dst_type: str,
    rel: str,
    src_id: str,
    dst_id: str,
) -> None:
    if src_type not in NODE_TYPES or dst_type not in NODE_TYPES:
        raise ValueError("entity type must be person, org, or project")
    allowed = RELATIONS.get(rel)
    if not allowed or (src_type, dst_type) not in allowed:
        raise ValueError(f"relation {rel!r} is not allowed from {src_type} to {dst_type}")
    if src_type == dst_type and str(src_id) == str(dst_id):
        raise ValueError("an edge cannot loop a node to itself")


def validate_epistemic(epistemic: str) -> None:
    if epistemic not in EPISTEMIC:
        raise ValueError("epistemic must be verified, stated, or inferred")


async def node_name(conn: asyncpg.Connection, kind: str, node_id: str) -> str:
    """Return the display name of a live node, or raise if it is missing."""
    if kind == "person":
        row = await conn.fetchrow(
            "SELECT display_name AS name FROM persons WHERE id=$1 AND merged_into IS NULL",
            node_id,
        )
    elif kind == "org":
        row = await conn.fetchrow(
            "SELECT name FROM organizations WHERE id=$1 AND merged_into IS NULL",
            node_id,
        )
    elif kind == "project":
        row = await conn.fetchrow(
            "SELECT name FROM projects WHERE id=$1 AND merged_into IS NULL",
            node_id,
        )
    else:
        raise ValueError("entity type must be person, org, or project")
    if not row:
        raise ValueError(f"{kind} {node_id} not found")
    return row["name"]


async def active_edge_id(
    conn: asyncpg.Connection,
    src_type: str,
    src_id: str,
    dst_type: str,
    dst_id: str,
    rel: str,
) -> Optional[int]:
    return await conn.fetchval(
        """SELECT id FROM edges
           WHERE src_type=$1 AND src_id=$2 AND dst_type=$3 AND dst_id=$4
             AND rel=$5 AND superseded_by IS NULL""",
        src_type, src_id, dst_type, dst_id, rel,
    )


async def _hop(conn: asyncpg.Connection, kind: str, node_id: str) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        """
        SELECT e.id AS edge_id, e.rel, e.epistemic, 'out' AS direction,
               e.dst_type AS node_type, e.dst_id AS node_id
        FROM edges e
        WHERE e.src_type = $1 AND e.src_id = $2::uuid AND e.superseded_by IS NULL
        UNION ALL
        SELECT e.id, e.rel, e.epistemic, 'in',
               e.src_type, e.src_id
        FROM edges e
        WHERE e.dst_type = $1 AND e.dst_id = $2::uuid AND e.superseded_by IS NULL
        LIMIT $3
        """,
        kind, node_id, _HOP_LIMIT,
    )
    hops = []
    for row in rows:
        name = None
        try:
            name = await node_name(conn, row["node_type"], str(row["node_id"]))
        except ValueError:
            name = None
        hops.append({
            "edge_id": int(row["edge_id"]),
            "rel": row["rel"],
            "epistemic": row["epistemic"],
            "direction": row["direction"],
            "node_type": row["node_type"],
            "node_id": str(row["node_id"]),
            "name": name,
        })
    return hops


async def neighborhood(
    conn: asyncpg.Connection,
    entity_type: str,
    entity_id: str,
    depth: int = 1,
) -> list[dict[str, Any]]:
    """Bounded neighborhood. Depth is capped at 2 so a call cannot dump the graph."""
    if entity_type not in NODE_TYPES:
        raise ValueError("entity type must be person, org, or project")
    await node_name(conn, entity_type, entity_id)
    depth = 1 if depth is None else int(depth)
    if depth < 1:
        raise ValueError("depth must be at least 1")
    depth = min(depth, 2)

    seen_nodes = {(entity_type, str(entity_id))}
    seen_edges: set[int] = set()
    frontier = [(entity_type, str(entity_id))]
    found: list[dict[str, Any]] = []
    for hop in range(depth):
        nxt: list[tuple[str, str]] = []
        for kind, nid in frontier:
            for edge in await _hop(conn, kind, nid):
                if edge["edge_id"] in seen_edges:
                    continue
                seen_edges.add(edge["edge_id"])
                edge["hop"] = hop + 1
                found.append(edge)
                key = (edge["node_type"], edge["node_id"])
                if key not in seen_nodes:
                    seen_nodes.add(key)
                    nxt.append(key)
        frontier = nxt
    return found


async def insert_edge(
    conn: asyncpg.Connection,
    *,
    src_type: str,
    src_id: str,
    dst_type: str,
    dst_id: str,
    rel: str,
    epistemic: str,
    supersedes_edge_id: Optional[int] = None,
    source_memory_id: Optional[str] = None,
    source_episode_id: Optional[str] = None,
) -> dict[str, Any]:
    """Insert an active edge. A superseded edge is retired, never deleted."""
    validate_relation(src_type, dst_type, rel, src_id, dst_id)
    validate_epistemic(epistemic)
    await node_name(conn, src_type, src_id)
    await node_name(conn, dst_type, dst_id)
    if source_memory_id:
        exists = await conn.fetchval("SELECT 1 FROM memories WHERE id=$1", source_memory_id)
        if not exists:
            raise ValueError(f"memory {source_memory_id} not found")
    if source_episode_id:
        exists = await conn.fetchval("SELECT 1 FROM episodes WHERE id=$1", source_episode_id)
        if not exists:
            raise ValueError(f"episode {source_episode_id} not found")

    if supersedes_edge_id is not None:
        old = await conn.fetchrow(
            "SELECT id, superseded_by FROM edges WHERE id=$1", supersedes_edge_id
        )
        if not old or old["superseded_by"] is not None:
            raise ValueError(f"edge {supersedes_edge_id} is not an active edge")
        # Retire in place first so the partial unique index allows a restatement
        # of the same relationship. The trigger then points the old row at the
        # successor. The old row is never deleted.
        retired = await conn.execute(
            """UPDATE edges SET superseded_by = id, updated_at = now()
               WHERE id=$1 AND superseded_by IS NULL""",
            supersedes_edge_id,
        )
        if retired != "UPDATE 1":
            raise ValueError(f"edge {supersedes_edge_id} is not an active edge")
    else:
        existing = await active_edge_id(conn, src_type, src_id, dst_type, dst_id, rel)
        if existing is not None:
            raise ValueError(f"active edge already exists ({existing}); supersede it to correct")

    new_id = await conn.fetchval(
        """INSERT INTO edges
           (src_type, src_id, dst_type, dst_id, rel, epistemic,
            source_memory_id, source_episode_id)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id""",
        src_type, src_id, dst_type, dst_id, rel, epistemic,
        source_memory_id, source_episode_id,
    )
    if supersedes_edge_id is not None:
        await conn.execute(
            """UPDATE edges SET superseded_by=$2, updated_at=now()
               WHERE id=$1 AND superseded_by = id""",
            supersedes_edge_id, new_id,
        )
    return {
        "edge_id": int(new_id),
        "src_type": src_type,
        "src_id": str(src_id),
        "dst_type": dst_type,
        "dst_id": str(dst_id),
        "rel": rel,
        "epistemic": epistemic,
        "superseded_edge_id": supersedes_edge_id,
    }


async def register_node(
    conn: asyncpg.Connection,
    *,
    entity_type: str,
    name: str,
    organization_id: Optional[str] = None,
) -> dict[str, Any]:
    name = (name or "").strip()
    if not name:
        raise ValueError("name must be non-empty")
    if entity_type == "org":
        if organization_id:
            raise ValueError("organization_id applies only to a project")
        node_id = await conn.fetchval(
            "INSERT INTO organizations (name) VALUES ($1) RETURNING id", name
        )
        return {"entity_type": "org", "entity_id": str(node_id)}
    if entity_type == "project":
        if organization_id:
            await node_name(conn, "org", organization_id)
        node_id = await conn.fetchval(
            """INSERT INTO projects (name, organization_id)
               VALUES ($1,$2) RETURNING id""",
            name, organization_id,
        )
        return {
            "entity_type": "project",
            "entity_id": str(node_id),
            "organization_id": str(organization_id) if organization_id else None,
        }
    raise ValueError("entity_type must be org or project")
