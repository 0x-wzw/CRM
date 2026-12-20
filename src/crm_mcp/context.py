"""Contextual layer, part 1: entity mentions + episode/person embeddings.

``build_context`` walks episodes that have not been contextualised yet and:

1. records every graph entity the conversation touches — participants
   directly, orgs/projects/persons by deterministic name/handle mention —
   into ``entity_mentions`` with provenance (episode + message ids, channel);
2. records ontology-shadow taxonomy concepts the conversation mentions
   (prefLabel/altLabel surfaces → ``concept_mentions``) when
   ``CIRM_ONTOLOGY_TAXONOMY`` is configured, and grounds the episode
   embedding with the matched canonical labels;
3. embeds the episode into the vector(1024) column so co-topic relevance
   becomes a pgvector query;
4. refreshes each participant's person embedding from their recent episodes.

Everything is deterministic and idempotent: re-running touches only episodes
whose embedding is still NULL. No raw message text leaves the database.
"""
from __future__ import annotations

import json
import re
from typing import Any

import asyncpg

from crm_mcp.ontology import _as_list, _concept_matchers, _scan_concepts, alias_map, load_taxonomy
from crm_mcp.semantic import embed_text, store_embedding

_CONTEXT_BATCH = 50
_MIN_NAME_LEN = 3


async def _known_entities(conn: asyncpg.Connection) -> list[dict]:
    """Live graph entities to look for inside conversations."""
    rows: list[dict] = []
    for row in await conn.fetch(
        "SELECT id::text AS entity_id, name AS surface FROM organizations WHERE merged_into IS NULL"
    ):
        rows.append({"entity_type": "org", **dict(row)})
    for row in await conn.fetch(
        "SELECT id::text AS entity_id, name AS surface FROM projects WHERE merged_into IS NULL"
    ):
        rows.append({"entity_type": "project", **dict(row)})
    for row in await conn.fetch(
        "SELECT id::text AS entity_id, display_name AS surface FROM persons WHERE merged_into IS NULL"
    ):
        rows.append({"entity_type": "person", **dict(row)})
    for row in await conn.fetch(
        "SELECT person_id::text AS entity_id, handle AS surface FROM handles"
    ):
        rows.append({"entity_type": "person", **dict(row)})
    return rows


def _matchers(entities: list[dict]) -> list[dict]:
    """Case-insensitive word-boundary matchers for names; exact-token for handles."""
    matchers: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for e in entities:
        surface = (e["surface"] or "").strip()
        if not surface:
            continue
        key = (e["entity_type"], e["entity_id"], surface.lower())
        if key in seen:
            continue
        seen.add(key)
        if surface.startswith("@") or "@" in surface or surface.isdigit():
            if len(surface) < 4:
                continue
            # Handle: match the raw handle or its leading local part (@user, jid).
            local = surface.split("@", 1)[0]
            alternatives = {surface.lower()}
            if local and len(local) >= _MIN_NAME_LEN and not local.isdigit():
                alternatives.add(local.lower())
            matchers.append({
                "entity_type": e["entity_type"], "entity_id": e["entity_id"],
                "surface": surface, "kind": "handle", "alternatives": alternatives,
            })
        elif len(surface) >= _MIN_NAME_LEN:
            pattern = re.compile(
                r"\b" + re.escape(surface).replace(r"\ ", r"\s+") + r"\b",
                re.IGNORECASE,
            )
            matchers.append({
                "entity_type": e["entity_type"], "entity_id": e["entity_id"],
                "surface": surface, "kind": "name", "pattern": pattern,
            })
    return matchers


def _scan_text(text: str, matchers: list[dict]) -> list[dict]:
    found: list[dict] = []
    lowered = (text or "").lower()
    for m in matchers:
        if m["kind"] == "handle":
            if any(alt in lowered for alt in m["alternatives"]):
                found.append(m)
        elif m["pattern"].search(text or ""):
            found.append(m)
    return found


async def _episode_messages(
    conn: asyncpg.Connection, message_ids: list[int]
) -> list[asyncpg.Record]:
    if not message_ids:
        return []
    return await conn.fetch(
        """SELECT id, channel, direction, sender_handle, content
           FROM raw_messages WHERE id = ANY($1) ORDER BY ts""",
        message_ids,
    )


def _as_list(key_points: Any) -> list[str]:
    """asyncpg returns jsonb as a string; normalise to a list of strings.

    Non-list shapes (str that is not JSON, dicts, scalars) become a single
    item or empty — never an iteration over characters.
    """
    if key_points is None:
        return []
    if isinstance(key_points, str):
        try:
            key_points = json.loads(key_points)
        except ValueError:
            return [key_points] if key_points.strip() else []
    if isinstance(key_points, dict):
        return [f"{k}: {v}" for k, v in key_points.items()]
    if isinstance(key_points, list):
        return [str(x) for x in key_points]
    return [str(key_points)]


async def build_context(conn: asyncpg.Connection, batch_size: int = _CONTEXT_BATCH) -> dict:
    """Contextualise up to ``batch_size`` episodes. Idempotent and deterministic."""
    matchers = _matchers(await _known_entities(conn))
    try:
        concept_matchers = _concept_matchers(alias_map(load_taxonomy()))
        taxonomy_labels = len(concept_matchers)
    except RuntimeError:
        concept_matchers = []
        taxonomy_labels = 0  # bad taxonomy path must not block contextualisation
    episodes = await conn.fetch(
        """SELECT id::text AS episode_id, participant_ids, topic, summary, key_points,
                  source_message_ids, started_at
           FROM episodes
           WHERE embedding IS NULL
           ORDER BY started_at DESC NULLS LAST
           LIMIT $1""",
        max(1, min(int(batch_size), 200)),
    )

    mentions_added = 0
    concepts_added = 0
    embedded = 0
    person_ids: set[str] = set()

    for ep in episodes:
        episode_id = ep["episode_id"]
        participants = [str(p) for p in (ep["participant_ids"] or [])]
        messages = await _episode_messages(conn, list(ep["source_message_ids"] or []))
        text_parts = [ep["topic"] or "", ep["summary"] or ""]
        text_parts.extend(_as_list(ep["key_points"]))
        text_parts.extend(m["content"] or "" for m in messages)

        # Ontology grounding: canonical labels join the embedding text so
        # co-topic relevance follows the shared taxonomy, not just vocabulary.
        grounding_labels: set[str] = set()
        if concept_matchers:
            for m in messages:
                for hit in _scan_concepts(m["content"] or "", concept_matchers):
                    grounding_labels.add(hit["label"])
            for hit in _scan_concepts(" ".join(text_parts), concept_matchers):
                grounding_labels.add(hit["label"])
        embed_text_parts = text_parts + sorted(grounding_labels)
        await store_embedding(conn, "episodes", "id", episode_id, embed_text(embed_text_parts))
        embedded += 1
        person_ids.update(participants)

        # Participant mentions: direct conversation evidence.
        mention_rows = [
            (episode_id, None, "person", pid, "participant", "context")
            for pid in participants
        ]
        # Name/handle mentions inside each message.
        for m in messages:
            for hit in _scan_text(m["content"] or "", matchers):
                mention_rows.append((
                    episode_id, m["id"], hit["entity_type"], hit["entity_id"],
                    hit["kind"], m["channel"],
                ))
        if mention_rows:
            await conn.executemany(
                """INSERT INTO entity_mentions
                       (episode_id, message_id, entity_type, entity_id, surface, channel)
                   VALUES ($1::uuid, $2, $3, $4::uuid, $5, $6)
                   ON CONFLICT (message_id, entity_type, entity_id) DO NOTHING""",
                mention_rows,
            )
            mentions_added += len(mention_rows)

        # Concept mentions (ontology-shadow taxonomy), per message where present.
        if concept_matchers:
            concept_rows = [
                (episode_id, m["id"], hit["label"], hit["alias"], m["channel"])
                for m in messages
                for hit in _scan_concepts(m["content"] or "", concept_matchers)
            ]
            if concept_rows:
                await conn.executemany(
                    """INSERT INTO concept_mentions
                           (episode_id, message_id, label, matched_alias, channel)
                       VALUES ($1::uuid, $2, $3, $4, $5)
                       ON CONFLICT (message_id, label, matched_alias) DO NOTHING""",
                    concept_rows,
                )
                concepts_added += len(concept_rows)

    refreshed = 0
    for pid in person_ids:
        await refresh_person_embedding(conn, pid)
        refreshed += 1

    return {
        "episodes_embedded": embedded,
        "mentions_recorded": mentions_added,
        "concepts_recorded": concepts_added,
        "taxonomy_labels": taxonomy_labels,
        "persons_updated": refreshed,
    }


async def refresh_person_embedding(conn: asyncpg.Connection, person_id: str) -> None:
    """Person embedding = L2-normalised mean of their recent episode embeddings."""
    rows = await conn.fetch(
        """SELECT embedding::text AS vec
           FROM episodes
           WHERE $1::uuid = ANY(participant_ids) AND embedding IS NOT NULL
           ORDER BY started_at DESC NULLS LAST
           LIMIT 20""",
        person_id,
    )
    if not rows:
        return
    from crm_mcp.semantic import EMBED_DIM, to_vector_literal

    acc = [0.0] * EMBED_DIM
    count = 0
    for row in rows:
        raw = (row["vec"] or "").strip("[]")
        if not raw:
            continue
        parts = raw.split(",")
        if len(parts) != EMBED_DIM:
            continue
        for i, p in enumerate(parts):
            acc[i] += float(p)
        count += 1
    if not count:
        return
    vec = [v / count for v in acc]
    norm = sum(v * v for v in vec) ** 0.5
    if norm > 0:
        vec = [v / norm for v in vec]
    literal = to_vector_literal(vec)
    if literal:
        await conn.execute(
            "UPDATE persons SET embedding = $2::vector WHERE id = $1::uuid",
            person_id, literal,
        )


async def episode_entities(conn: asyncpg.Connection, episode_id: str) -> list[dict]:
    """Entities one conversation touches (read helper for briefings/tools)."""
    rows = await conn.fetch(
        """SELECT entity_type, entity_id::text AS entity_id,
                  MIN(surface) AS surface, COUNT(*) AS mentions
           FROM entity_mentions
           WHERE episode_id = $1::uuid
           GROUP BY entity_type, entity_id
           ORDER BY mentions DESC""",
        episode_id,
    )
    return [dict(r) for r in rows]


async def person_context(conn: asyncpg.Connection, person_id: str) -> dict:
    """Which conversations, entities and ontology concepts a person touches."""
    # Entities from every episode the person joins, plus anything mentioned in
    # messages they authored on their mapped handles.
    mentions = await conn.fetch(
        """SELECT m.entity_type, m.entity_id::text AS entity_id, COUNT(*) AS mentions,
                  COUNT(DISTINCT m.episode_id) AS episodes
           FROM entity_mentions m
           WHERE m.episode_id IN (
                     SELECT e.id FROM episodes e
                     WHERE $1::uuid = ANY(e.participant_ids))
              OR (m.entity_type = 'person'
                  AND m.message_id IN (
                      SELECT rm.id FROM raw_messages rm
                      WHERE rm.sender_handle IN (
                          SELECT handle FROM handles WHERE person_id = $1::uuid)))
           GROUP BY m.entity_type, m.entity_id
           ORDER BY mentions DESC
           LIMIT 50""",
        person_id,
    )
    # Ontology concepts grounding the conversations this person joins.
    concepts = await conn.fetch(
        """SELECT c.label, COUNT(*) AS mentions
           FROM concept_mentions c
           WHERE c.episode_id IN (
               SELECT DISTINCT e.id FROM episodes e
               WHERE $1::uuid = ANY(e.participant_ids)
           )
           GROUP BY c.label
           ORDER BY mentions DESC
           LIMIT 20""",
        person_id,
    )
    episodes_touched = await conn.fetchval(
        """SELECT COUNT(DISTINCT m.episode_id)
           FROM entity_mentions m WHERE m.entity_id = $1::uuid""",
        person_id,
    )
    return {
        "person_id": person_id,
        "episodes_touched": int(episodes_touched or 0),
        "entity_links": [dict(r) for r in mentions],
        "concepts": [dict(r) for r in concepts],
    }


async def context_overview(conn: asyncpg.Connection) -> dict:
    """Coverage snapshot for `crm-mcp status` / ops dashboards."""
    return {
        "episodes_total": int(await conn.fetchval("SELECT COUNT(*) FROM episodes")),
        "episodes_embedded": int(await conn.fetchval(
            "SELECT COUNT(*) FROM episodes WHERE embedding IS NOT NULL")),
        "mention_rows": int(await conn.fetchval("SELECT COUNT(*) FROM entity_mentions")),
        "open_link_candidates": int(await conn.fetchval(
            "SELECT COUNT(*) FROM link_candidates WHERE status = 'open'")),
    }
