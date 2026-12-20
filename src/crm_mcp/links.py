"""Hidden links: deterministic inference of relationships not yet in the graph.

Everything proposed here is derived from conversations that already sit in
the immutable ledger, with full provenance (episode + message ids, channels)
and a 0..1 deterministic score. Inferred links never touch the graph
directly: they land in ``link_candidates`` with status ``open`` and a human
accepts them through the existing approval-gated ``assert_edge`` /
``merge_persons`` flow (``crm-mcp links accept``). Acceptance creates an
``inferred`` edge — labeled as inferred, never promotion-eligible.

Signals (no raw message text ever leaves the database):
  * co-participation  — two persons reconstruct the same conversations
  * co-mention        — a person and an org/project recur in the same episodes
  * co-topic          — pgvector cosine between person embeddings: persons who
                        talk about the same things but never shared a thread
  * identity          — the same normalized display name on disjoint handle
                        sets: almost always one person seen twice
"""
from __future__ import annotations

import json
from typing import Any, Optional

import asyncpg

from crm_mcp.semantic import similar_persons

# Relations that can be asserted through the approval-gated edge flow.
EDGE_RELS = frozenset({"works_at", "leads", "member_of", "part_of", "knows", "introduced_by"})

# Co-participation: a pair that shared >= STRONG_EPISODES episodes is a strong
# knows candidate; one shared episode needs both sides to have spoken.
STRONG_EPISODES = 2
# Co-mention: person/org and person/project pairs recurring in >= MIN_MENTION_EPISODES.
MIN_MENTION_EPISODES = 2
# Co-topic: cosine distance threshold between person embeddings (0.35 ~ 0.65 similarity).
COTOPIC_MAX_DISTANCE = 0.35
COTOPIC_SCORE = 0.5


async def _has_active_edge(conn: asyncpg.Connection, src_type: str, src_id: str,
                           dst_type: str, dst_id: str, rel: str) -> bool:
    row = await conn.fetchrow(
        """SELECT 1 FROM edges
           WHERE ((src_type=$1 AND src_id=$2::uuid AND dst_type=$3 AND dst_id=$4::uuid)
               OR (src_type=$3 AND src_id=$4::uuid AND dst_type=$1 AND dst_id=$2::uuid))
             AND rel=$5 AND superseded_by IS NULL
           LIMIT 1""",
        src_type, src_id, dst_type, dst_id, rel,
    )
    return row is not None


async def _upsert_candidate(
    conn: asyncpg.Connection,
    *,
    src_type: str, src_id: str,
    dst_type: str, dst_id: str,
    rel: str, score: float, rationale: str, evidence: dict[str, Any],
) -> bool:
    """Insert or refresh an open candidate. Non-open rows are never rewritten."""
    row = await conn.fetchrow(
        """SELECT status FROM link_candidates
           WHERE src_type=$1 AND src_id=$2::uuid AND dst_type=$3 AND dst_id=$4::uuid AND rel=$5""",
        src_type, src_id, dst_type, dst_id, rel,
    )
    if row and row["status"] != "open":
        return False  # submitted/accepted/dismissed: a human already has it
    await conn.execute(
        """INSERT INTO link_candidates
               (src_type, src_id, dst_type, dst_id, rel, score, rationale, evidence)
           VALUES ($1,$2::uuid,$3,$4::uuid,$5,$6,$7,$8::jsonb)
           ON CONFLICT (src_type, src_id, dst_type, dst_id, rel) DO UPDATE SET
               score = EXCLUDED.score,
               rationale = EXCLUDED.rationale,
               evidence = EXCLUDED.evidence,
               updated_at = now()""",
        src_type, src_id, dst_type, dst_id, rel,
        max(0.0, min(1.0, float(score))), rationale,
        json.dumps(evidence, default=str),
    )
    return True


async def _co_participation(conn: asyncpg.Connection) -> dict[str, dict[str, Any]]:
    """Episode-level co-participation between live persons, with channel spread."""
    rows = await conn.fetch(
        """WITH pairs AS (
               SELECT e.id AS episode_id, e.source_message_ids,
                      p1.person_id AS a, p2.person_id AS b
               FROM episodes e
               CROSS JOIN LATERAL unnest(e.participant_ids) AS p1(person_id)
               CROSS JOIN LATERAL unnest(e.participant_ids) AS p2(person_id)
               WHERE p1.person_id < p2.person_id
           ),
           spread AS (
               SELECT p.a, p.b,
                      COUNT(DISTINCT p.episode_id) AS shared,
                      ARRAY_AGG(DISTINCT p.episode_id) AS episode_ids
               FROM pairs p
               JOIN persons pa ON pa.id = p.a AND pa.merged_into IS NULL
               JOIN persons pb ON pb.id = p.b AND pb.merged_into IS NULL
               GROUP BY p.a, p.b
               HAVING COUNT(DISTINCT p.episode_id) >= 1
           )
           SELECT s.a::text AS a, s.b::text AS b, s.shared AS shared,
                  s.episode_ids AS episode_ids, COALESCE(ch.channels, '{}') AS channels
           FROM spread s
           LEFT JOIN (
               SELECT p.a, p.b, ARRAY_AGG(DISTINCT rm.channel) AS channels
               FROM pairs p
               JOIN LATERAL unnest(p.source_message_ids) AS mid ON TRUE
               JOIN raw_messages rm ON rm.id = mid
               GROUP BY p.a, p.b
           ) ch ON ch.a = s.a AND ch.b = s.b""",
    )
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        key = f"{r['a']}|{r['b']}"
        channels = [c for c in (r["channels"] or []) if c]
        out[key] = {
            "a": str(r["a"]), "b": str(r["b"]), "shared": int(r["shared"]),
            "episode_ids": [str(e) for e in (r["episode_ids"] or [])][:20],
            "channels": sorted(set(channels))[:10],
        }
    return out


async def infer_hidden_links(conn: asyncpg.Connection) -> dict:
    """Scan conversations and propose every hidden link not yet in the graph.

    Deterministic, idempotent, evidence-backed. Existing open candidates are
    refreshed; submitted/accepted/dismissed rows are never rewritten.
    """
    created = 0

    # --- 1. person<->person knows (co-participation) -------------------------
    pairs = await _co_participation(conn)
    for key, info in pairs.items():
        a, b = info["a"], info["b"]
        if a == b:
            continue
        if await _has_active_edge(conn, "person", a, "person", b, "knows"):
            continue
        if info["shared"] >= STRONG_EPISODES:
            score = min(0.95, 0.55 + 0.1 * (info["shared"] - STRONG_EPISODES + 1))
            rationale = (
                f"co-participants in {info['shared']} reconstructed conversations "
                f"across {len(info['channels'])} platform(s)"
            )
        elif info["shared"] == 1:
            score = 0.7
            rationale = "co-participants in one conversation"
        else:
            continue
        evidence = {
            "signal": "co_participation",
            "episode_ids": info["episode_ids"],
            "channels": info["channels"],
            "shared_episodes": info["shared"],
        }
        if await _upsert_candidate(
            conn, src_type="person", src_id=a, dst_type="person", dst_id=b,
            rel="knows", score=score, rationale=rationale, evidence=evidence,
        ):
            created += 1

    # --- 2. co-mention person<->org / person<->project / project<->org -------
    mention_rows = await conn.fetch(
        """WITH ep AS (
               SELECT m.episode_id, m.entity_type, m.entity_id, m.channel
               FROM entity_mentions m
               GROUP BY m.episode_id, m.entity_type, m.entity_id, m.channel
           )
           SELECT src.entity_type AS src_type, src.entity_id::text AS src_id,
                  dst.entity_type AS dst_type, dst.entity_id::text AS dst_id,
                  COUNT(DISTINCT src.episode_id) AS shared,
                  ARRAY_AGG(DISTINCT src.episode_id::text) AS episode_ids,
                  ARRAY_AGG(DISTINCT src.channel) AS channels
           FROM ep src
           JOIN ep dst
             ON src.episode_id = dst.episode_id
            AND NOT (src.entity_type = dst.entity_type AND src.entity_id = dst.entity_id)
           WHERE (src.entity_type = 'person' AND dst.entity_type IN ('org','project'))
              OR (src.entity_type = 'project' AND dst.entity_type = 'org')
           GROUP BY src.entity_type, src.entity_id, dst.entity_type, dst.entity_id
           HAVING COUNT(DISTINCT src.episode_id) >= $1""",
        MIN_MENTION_EPISODES,
    )
    rel_for = {("person", "org"): "works_at", ("person", "project"): "member_of",
               ("project", "org"): "part_of"}
    for r in mention_rows:
        src_type, src_id = r["src_type"], r["src_id"]
        dst_type, dst_id = r["dst_type"], r["dst_id"]
        rel = rel_for[(src_type, dst_type)]
        if await _has_active_edge(conn, src_type, src_id, dst_type, dst_id, rel):
            continue
        shared = int(r["shared"])
        score = min(0.9, 0.5 + 0.1 * (shared - MIN_MENTION_EPISODES + 1))
        channels = [c for c in (r["channels"] or []) if c]
        rationale = (
            f"mentioned together in {shared} conversation(s) "
            f"across {len(set(channels))} platform(s)"
        )
        evidence = {
            "signal": "co_mention",
            "episode_ids": [str(e) for e in (r["episode_ids"] or [])][:20],
            "channels": sorted(set(channels))[:10],
            "shared_episodes": shared,
        }
        if await _upsert_candidate(
            conn, src_type=src_type, src_id=src_id, dst_type=dst_type, dst_id=dst_id,
            rel=rel, score=score, rationale=rationale, evidence=evidence,
        ):
            created += 1

    # --- 3. co-topic knows (semantic, no shared episodes) --------------------
    embedded = await conn.fetch(
        """SELECT id::text AS person_id FROM persons
           WHERE merged_into IS NULL AND embedding IS NOT NULL"""
    )
    seen_pairs: set[tuple[str, str]] = set()
    for row in embedded:
        pid = row["person_id"]
        neighbors = await similar_persons(
            conn, pid, max_cosine_distance=COTOPIC_MAX_DISTANCE, limit=5,
        )
        for nb in neighbors:
            other = nb["person_id"]
            pair = tuple(sorted((pid, other)))
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            a, b = pair
            if a == b:
                continue
            shared_episode = await conn.fetchval(
                """SELECT COUNT(*) FROM episodes
                   WHERE $1::uuid = ANY(participant_ids)
                     AND $2::uuid = ANY(participant_ids)""",
                a, b,
            )
            if int(shared_episode or 0) > 0:
                continue  # co-participation signal already covers them
            if await _has_active_edge(conn, "person", a, "person", b, "knows"):
                continue
            similarity = 1.0 - float(nb["distance"])
            rationale = (
                "co-topic without shared conversations: topic vectors match at "
                f"{similarity:.2f} cosine similarity"
            )
            evidence = {
                "signal": "co_topic",
                "cosine_similarity": round(similarity, 4),
                "shared_episodes": 0,
            }
            if await _upsert_candidate(
                conn, src_type="person", src_id=a, dst_type="person", dst_id=b,
                rel="knows", score=COTOPIC_SCORE, rationale=rationale, evidence=evidence,
            ):
                created += 1

    # --- 4. identity: same normalized name on disjoint channel sets ---------
    # handles are UNIQUE per (channel, handle), so a handle can never map to
    # two persons; the real duplicate signal is the same normalized identity
    # token seen on disjoint platform sets (never the same channel twice).
    dup_rows = await conn.fetch(
        """SELECT norm_name, ARRAY_AGG(person_id) AS person_ids
           FROM (
               SELECT id::text AS person_id,
                      REGEXP_REPLACE(
                          LOWER(REGEXP_REPLACE(display_name, '[^A-Za-z0-9\\s]', '', 'g')),
                          '\\s+', ' ', 'g') AS norm_name
               FROM persons
               WHERE merged_into IS NULL AND display_name IS NOT NULL
           ) t
           WHERE LENGTH(norm_name) >= 3
           GROUP BY norm_name
           HAVING COUNT(*) >= 2"""
    )
    for r in dup_rows:
        ids = [str(i) for i in (r["person_ids"] or [])]
        norm_name = (r["norm_name"] or "").strip()
        if not norm_name or len(norm_name) < 3:
            continue
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                a, b = sorted((ids[i], ids[j]))
                overlap = await conn.fetchval(
                    """SELECT COUNT(DISTINCT h1.channel)
                       FROM handles h1, handles h2
                       WHERE h1.person_id = $1::uuid AND h2.person_id = $2::uuid
                         AND h1.channel = h2.channel""",
                    a, b,
                )
                if int(overlap or 0) > 0:
                    continue  # both seen on the same platform: distinct people
                if await _upsert_candidate(
                    conn, src_type="person", src_id=a,
                    dst_type="person", dst_id=b,
                    rel="merge_person", score=0.85,
                    rationale=(
                        "same normalized identity token on disjoint platform "
                        "handle sets: likely one person captured twice"
                    ),
                    evidence={"signal": "identity", "normalized_name": norm_name},
                ):
                    created += 1

    # --- 5. identity: same contact key across platforms (email/phone) -------
    # The strongest automatic signal: two person rows whose handles normalise
    # to the same email or phone on different platforms.
    from crm_mcp.identity import infer_shared_contact_identities

    created += await infer_shared_contact_identities(conn)

    open_count = int(await conn.fetchval(
        "SELECT COUNT(*) FROM link_candidates WHERE status = 'open'"
    ))
    return {"candidates_proposed": created, "open_candidates": open_count}


async def reconcile_candidates(conn: asyncpg.Connection) -> dict:
    """Sync submitted candidates with their approval outcomes.

    After a human approves (or rejects) the Notion card behind a candidate's
    request_id, the approvals ledger records the terminal state; this moves
    the candidate to accepted (with the resulting edge id when present) or
    dismissed. Idempotent.
    """
    rows = await conn.fetch(
        """SELECT c.id, c.rel, c.request_id, a.status AS approval_status, a.result
           FROM link_candidates c
           JOIN approvals a ON a.request_id = c.request_id
           WHERE c.status = 'submitted'"""
    )
    accepted = 0
    dismissed = 0
    for r in rows:
        status = r["approval_status"]
        if status == "approved":
            edge_id = None
            if r["rel"] != "merge_person" and r["result"] and r["result"] != "success":
                try:
                    payload = json.loads(r["result"])
                    edge_id = payload.get("edge_id")
                except (ValueError, TypeError):
                    edge_id = None
            await conn.execute(
                """UPDATE link_candidates
                   SET status='accepted', resolved_edge_id=$2, updated_at=now()
                   WHERE id=$1""",
                r["id"], edge_id,
            )
            accepted += 1
        elif status in ("rejected", "expired"):
            await conn.execute(
                """UPDATE link_candidates
                   SET status='dismissed', updated_at=now() WHERE id=$1""",
                r["id"],
            )
            dismissed += 1
        # 'error': leave submitted for a re-run once the cause is fixed
    return {"accepted": accepted, "dismissed": dismissed}


async def list_candidates(
    conn: asyncpg.Connection,
    *,
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    status: str = "open",
    limit: int = 20,
) -> list[dict]:
    """Candidates touching one entity, or all of them. Evidence included."""
    entity_type = (entity_type or "").strip()
    entity_id = (entity_id or "").strip()
    limit = max(1, min(int(limit), 100))
    if entity_type:
        rows = await conn.fetch(
            """SELECT id, src_type, src_id::text AS src_id, dst_type,
                      dst_id::text AS dst_id, rel, score, rationale, evidence,
                      status, resolved_edge_id, created_at
               FROM link_candidates
               WHERE status = $1
                 AND ((src_type = $2 AND src_id = $3::uuid)
                   OR (dst_type = $2 AND dst_id = $3::uuid))
               ORDER BY score DESC, created_at DESC
               LIMIT $4""",
            status, entity_type, entity_id, limit,
        )
    else:
        rows = await conn.fetch(
            """SELECT id, src_type, src_id::text AS src_id, dst_type,
                      dst_id::text AS dst_id, rel, score, rationale, evidence,
                      status, resolved_edge_id, created_at
               FROM link_candidates
               WHERE status = $1
               ORDER BY score DESC, created_at DESC
               LIMIT $2""",
            status, limit,
        )
    return [dict(r) for r in rows]


async def dismiss_candidate(conn: asyncpg.Connection, candidate_id: int) -> bool:
    result = await conn.execute(
        """UPDATE link_candidates SET status='dismissed', updated_at=now()
           WHERE id=$1 AND status IN ('open','submitted')""",
        candidate_id,
    )
    return result == "UPDATE 1"
