"""Deterministic semantic layer: hashed-lexical embeddings on pgvector.

CIRM must stay useful with zero API spend and zero external model calls, so
relevance is computed from a deterministic feature-hashed lexical embedding:
word and bigram features are hashed into a fixed 1024-dim space and
L2-normalised. Two conversations about the same topics land close together in
cosine space, which is all the hidden-link inference and vault cross-linking
need. The vector(1024) columns are model-ready: swapping in a model-backed
``embed_text`` later is a one-function change, and re-embedding is a
re-run of ``build_context`` after clearing the columns.
"""
from __future__ import annotations

import hashlib
import math
import re
from typing import Iterable, Optional

import asyncpg

EMBED_DIM = 1024

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")


def _tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall((text or "").lower())


def _slot(feature: str) -> int:
    """Stable 64-bit FNV-1a hash of the feature, folded into [0, EMBED_DIM)."""
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "little") % EMBED_DIM


def _sign(feature: str) -> float:
    """Second hash decides the sign, so collisions tend to cancel."""
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8, salt=b"s").digest()
    return 1.0 if digest[0] % 2 == 0 else -1.0


def embed_text(text: str | Iterable[str]) -> list[float]:
    """Deterministic 1024-dim hashed-lexical embedding, L2-normalised.

    Accepts a string or an iterable of strings (they are joined with
    newlines first). Empty input yields the zero vector.
    """
    if not isinstance(text, str):
        text = "\n".join(text or [])
    vec = [0.0] * EMBED_DIM
    toks = _tokens(text)[:4096]  # bound work for pathological inputs
    features: list[str] = list(toks)
    features.extend(f"{a} {b}" for a, b in zip(toks, toks[1:]))  # bigrams
    for feature in features:
        vec[_slot(feature)] += _sign(feature)
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def cosine(a: list[float] | None, b: list[float] | None) -> float:
    if not a or not b:
        return 0.0
    num = sum(x * y for x, y in zip(a, b))
    den = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return num / den if den else 0.0


def to_vector_literal(vec: list[float] | None) -> Optional[str]:
    """Render as the text literal pgvector casts from (``$1::vector``)."""
    if not vec:
        return None
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


async def store_embedding(
    conn: asyncpg.Connection,
    table: str,
    id_column: str,
    row_id: str,
    vec: list[float],
) -> None:
    """Write an embedding. ``table``/``id_column`` are module constants only."""
    literal = to_vector_literal(vec)
    if table not in ("episodes", "persons") or id_column != "id":
        raise ValueError("embedding store is limited to episodes/persons by id")
    if literal is None:
        return
    await conn.execute(
        f"UPDATE {table} SET embedding = $2::vector WHERE id = $1::uuid",
        row_id, literal,
    )


async def similar_persons(
    conn: asyncpg.Connection,
    person_id: str,
    *,
    max_cosine_distance: float = 0.35,
    limit: int = 5,
    exclude: set[str] | None = None,
) -> list[dict]:
    """Persons whose conversation topics sit closest to ``person_id``'s.

    Uses pgvector cosine distance (``<=>``: 0 = identical, 1 = unrelated).
    Only persons that already carry an embedding are returned; IDs only —
    callers add their own evidence. This is the co-topic hidden-link signal.
    """
    exclude = {str(e) for e in (exclude or set())}
    rows = await conn.fetch(
        """
        WITH anchor AS (
            SELECT embedding FROM persons
            WHERE id = $1::uuid AND embedding IS NOT NULL
        )
        SELECT p.id::text AS person_id, (p.embedding <=> anchor.embedding) AS distance
        FROM persons p CROSS JOIN anchor
        WHERE p.id <> $1::uuid
          AND p.merged_into IS NULL
          AND p.embedding IS NOT NULL
          AND (p.embedding <=> anchor.embedding) <= $2
        ORDER BY p.embedding <=> anchor.embedding
        LIMIT $3
        """,
        person_id, max_cosine_distance, limit + len(exclude) + 5,
    )
    return [
        {"person_id": r["person_id"], "distance": float(r["distance"])}
        for r in rows
        if r["person_id"] not in exclude
    ][:limit]
