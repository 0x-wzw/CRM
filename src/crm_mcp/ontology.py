"""Ontology-shadow integration: read the T0 taxonomy, export the corpus.

ontology-shadow is the T0 observation harness (see its own repository README)
that turns sanitized conversation copies into human-gated taxonomy and
ontology proposals. CIRM integrates with it in two strictly read-only
directions:

1. **Consume (read-only).** ``CIRM_ONTOLOGY_TAXONOMY`` may point at the
   shadow's derived ``taxonomy.json``. Its prefLabels and altLabels give
   CIRM a concept vocabulary: conversations that mention a type or one of
   its aliases record a ``concept_mentions`` row, and the matched labels
   join the episode embedding so co-topic relevance is ontology-grounded.
   The file is only ever read; CIRM never writes shadow state.

2. **Feed (observe-only).** ``crm-mcp ontology export`` writes redacted,
   per-episode digest prose into ``CIRM_SHADOW_CORPUS_DIR`` — exactly the
   sanitized-corpus format the shadow observer mines with Hearst patterns.
   Nothing is automated end to end: CIRM writes files, a human runs the
   shadow loop, proposals stay human-gated. No T1+ promotion, no Neo gate
   required — and none claimed.

The export refuses to run without an explicit directory and refuses any
directory at or under the live vault root, mirroring the observer's own
guard.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional

import asyncpg

from crm_mcp.vault_export import _redact


def taxonomy_path() -> Optional[Path]:
    raw = (os.environ.get("CIRM_ONTOLOGY_TAXONOMY") or "").strip()
    return Path(raw).expanduser() if raw else None


def corpus_dir() -> Optional[Path]:
    raw = (os.environ.get("CIRM_SHADOW_CORPUS_DIR") or "").strip()
    return Path(raw).expanduser() if raw else None


def load_taxonomy(path: Optional[Path] = None) -> dict[str, Any]:
    """Load the shadow-derived taxonomy. Unset → empty (feature degrades
    gracefully); set but unreadable/invalid → fail loudly."""
    path = path or taxonomy_path()
    if not path:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RuntimeError(f"CIRM_ONTOLOGY_TAXONOMY points at a missing file: {path}") from exc
    except ValueError as exc:
        raise RuntimeError(f"CIRM_ONTOLOGY_TAXONOMY is not valid JSON: {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("types"), dict):
        raise RuntimeError(f"CIRM_ONTOLOGY_TAXONOMY has no 'types' object: {path}")
    return data


def alias_map(taxonomy: dict[str, Any]) -> dict[str, str]:
    """prefLabel + altLabel lookup: alias/type-name → canonical type label.

    Ambiguous aliases (two types claiming the same surface) are dropped —
    the shadow loop's rule applies here too: ungrounded matches are skipped,
    never guessed.
    """
    lookup: dict[str, str] = {}
    clashes: set[str] = set()
    for label, spec in (taxonomy.get("types") or {}).items():
        label = str(label).strip().lower()
        if not label:
            continue
        surfaces = [label]
        for alias in (spec or {}).get("aliases") or []:
            alias = str(alias).strip().lower()
            if alias:
                surfaces.append(alias)
        for surface in surfaces:
            if surface in lookup and lookup[surface] != label:
                clashes.add(surface)
            elif surface not in lookup:
                lookup[surface] = label
    for surface in clashes:
        lookup.pop(surface, None)
    return lookup


def _as_list(key_points: Any) -> list[str]:
    """asyncpg returns jsonb as a string; normalise to a list of strings."""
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


def _concept_matchers(lookup: dict[str, str]) -> list[dict[str, Any]]:
    matchers: list[dict[str, Any]] = []
    for surface, label in sorted(lookup.items()):
        if len(surface) < 3:
            continue
        pattern = re.compile(r"\b" + re.escape(surface) + r"\b", re.IGNORECASE)
        matchers.append({"label": label, "alias": surface, "pattern": pattern})
    return matchers


def _scan_concepts(text: str, matchers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for m in matchers:
        if m["pattern"].search(text or ""):
            hits.append(m)
    return hits


def _guard_export_dir(out_dir: Path) -> None:
    vault = Path(os.path.expanduser(
        os.environ.get("CIRM_VAULT_ROOT")
        or str(Path.home() / "Documents" / "Vault")
    )).resolve()
    resolved = out_dir.resolve()
    if resolved == vault or vault in resolved.parents or resolved in vault.parents:
        raise RuntimeError(
            "refusing to export the shadow corpus into or from the live vault; "
            "point CIRM_SHADOW_CORPUS_DIR at a standalone staging directory"
        )


async def export_shadow_corpus(
    conn: asyncpg.Connection,
    out_dir: Optional[Path] = None,
    *,
    batch: int = 200,
) -> dict[str, Any]:
    """Write redacted per-episode digest prose for the shadow observer.

    Only ``CIRM_SHADOW_CORPUS_DIR`` (or the explicit argument) is written;
    the vault, the shadow state and every platform stay untouched. Content
    is ids + redacted prose: participants appear as structural short ids,
    handles and contact values are redacted, message text is never included
    verbatim — only the episode's own topic/summary/key points, which came
    from the extraction pipeline, redacted again here.
    """
    out_dir = out_dir or corpus_dir()
    if not out_dir:
        raise RuntimeError(
            "CIRM_SHADOW_CORPUS_DIR is not set. Point it at an empty staging "
            "directory (never the vault) and run the shadow observer on it."
        )
    out_dir = Path(out_dir).expanduser()
    _guard_export_dir(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    episodes = await conn.fetch(
        """SELECT id::text AS episode_id, topic, summary, key_points,
                  participant_ids, started_at
           FROM episodes
           ORDER BY started_at DESC NULLS LAST
           LIMIT $1""",
        max(1, min(int(batch), 1000)),
    )
    # Identity tokens: participant names + handles, so digests carry only ids.
    identity_rows = await conn.fetch(
        """SELECT p.id::text AS person_id, p.display_name,
                  ARRAY_REMOVE(ARRAY_AGG(h.handle), NULL) AS handles
           FROM persons p
           LEFT JOIN handles h ON h.person_id = p.id
           WHERE p.merged_into IS NULL
           GROUP BY p.id, p.display_name"""
    )
    secrets_by_person = {
        r["person_id"]: [r["display_name"] or "", *(r["handles"] or [])]
        for r in identity_rows
    }

    taxonomy = load_taxonomy()
    matchers = _concept_matchers(alias_map(taxonomy))

    written = 0
    concept_hits = 0
    for ep in episodes:
        participants = [str(p) for p in (ep["participant_ids"] or [])]
        # Digest prose: Hearst-friendly summary/key points, PII-redacted.
        body_parts = [ep["summary"] or ""] + _as_list(ep["key_points"])
        secrets: list[str] = []
        for pid in participants:
            secrets.extend(secrets_by_person.get(pid, []))
        # Also redact every other identity in the ledger — digests never name anyone.
        secrets.extend(v for vals in secrets_by_person.values() for v in vals)
        participant_tags = " ".join(
            f"[cirm-person-{_short(pid)}]" for pid in participants
        ) or "[no-participants]"
        lines = [
            f"# CIRM episode {ep['episode_id'][:8]} — {ep['topic'] or 'untitled'}",
            "",
            f"Participants: {participant_tags}",
            "",
        ]
        for part in body_parts:
            part = (part or "").strip()
            if part:
                lines.append(_redact(part, sorted(set(secrets), key=len, reverse=True)))
        concept_line = []
        text = "\n".join(lines)
        for hit in _scan_concepts(text, matchers):
            concept_line.append(f"{hit['alias']} is a {hit['label']}")
            concept_hits += 1
        if concept_line:
            lines += ["", "Concept grounding (from the shadow taxonomy):"] + sorted(
                set(concept_line)
            )
        lines += ["", f"Observed on: {ep['started_at'].date().isoformat() if ep['started_at'] else 'unknown'}", ""]
        target = out_dir / f"cirm-episode-{ep['episode_id'][:8]}.md"
        tmp = target.with_suffix(".md.tmp")
        tmp.write_text("\n".join(lines), encoding="utf-8")
        os.replace(tmp, target)
        written += 1

    return {
        "episodes_exported": written,
        "files": written,
        "corpus_dir": str(out_dir),
        "taxonomy_loaded": bool(taxonomy),
        "concept_labels": len(alias_map(taxonomy)),
        "concept_groundings": concept_hits,
    }


def _short(person_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", person_id)[:8]


async def ontology_status(conn: asyncpg.Connection) -> dict[str, Any]:
    """Integration snapshot: taxonomy presence + concept mention coverage."""
    taxonomy = {}
    path = taxonomy_path()
    if path:
        taxonomy = load_taxonomy()
    lookup = alias_map(taxonomy)
    return {
        "taxonomy_path": str(path) if path else None,
        "taxonomy_loaded": bool(taxonomy),
        "taxonomy_version": taxonomy.get("version"),
        "concept_labels": len(lookup),
        "concept_mentions": int(await conn.fetchval("SELECT COUNT(*) FROM concept_mentions")),
        "episodes_with_concepts": int(await conn.fetchval(
            "SELECT COUNT(DISTINCT episode_id) FROM concept_mentions")),
        "corpus_dir": str(corpus_dir()) if corpus_dir() else None,
    }
