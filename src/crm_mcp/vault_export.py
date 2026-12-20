"""Promotion of curated CIRM facts into a Markdown knowledge vault.

Boundary rules (CIL independence):
- Only verified/stated, non-expired memories are eligible.
- The note contains IDs and redacted facts, never raw handles or raw message text.
- The note path is fixed under CIRM_VAULT_REPORT_DIR and derived from the person UUID.

Configuration (environment):
  CIRM_VAULT_ROOT       vault directory (default ~/Documents/Vault)
  CIRM_VAULT_REPORT_DIR report folder inside the vault (see schema_v2)
  CIRM_AUTHORSHIP_TAG   tag identifying the writer (default "cirm-agent"). It is
                        part of the note body, so changing it changes note hashes.
- Writing is approval-gated; this module only builds/writes the note once called
  by the approved executor in writes.py.
"""
from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import asyncpg

from crm_mcp import schema_v2

VAULT_ROOT = Path(os.path.expanduser(
    os.environ.get("CIRM_VAULT_ROOT") or str(Path.home() / "Documents" / "Vault")
))
REPORT_PREFIX = schema_v2.REPORT_DIR
AUTHORSHIP_TAG = os.environ.get("CIRM_AUTHORSHIP_TAG") or "cirm-agent"
if not re.match(r"^[a-z0-9][a-z0-9-]{0,63}$", AUTHORSHIP_TAG):
    raise ValueError("CIRM_AUTHORSHIP_TAG must be a lowercase tag (a-z, 0-9, '-')")


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE_RE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{5,}\d(?!\w)")


def _redact(text: str, secrets: list[str]) -> str:
    out = text or ""
    # Case-insensitive replacement; tokens are added separately with word boundaries.
    for secret in sorted({s for s in secrets if s and len(s) >= 3}, key=len, reverse=True):
        out = re.sub(re.escape(secret), "[redacted]", out, flags=re.IGNORECASE)
    out = EMAIL_RE.sub("[redacted]", out)
    out = PHONE_RE.sub("[redacted]", out)
    return out


def _assert_no_pii(text: str, secrets: list[str], structural: tuple[str, ...] = ()) -> None:
    """Fail closed if a high-risk pattern or identity token survives redaction."""
    # Dates, UUIDs and UUID-derived short ids contain digit/hyphen runs that look
    # like phones to the conservative regex; they are structural metadata, not
    # contact data. A short id such as "08075331" is all digits for ~2% of UUIDs.
    # Order matters: drop whole UUIDs before short ids, or removing a short id
    # would truncate a UUID into phone-like fragments ("-4982-9881-...").
    scrubbed = re.sub(
        r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
        "", text,
    )
    for token in structural:
        if token:
            scrubbed = re.sub(r"\b" + re.escape(token) + r"\b", "", scrubbed)
    scrubbed = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", "", scrubbed)
    if EMAIL_RE.search(scrubbed) or PHONE_RE.search(scrubbed):
        raise ValueError("vault note still contains an email or phone pattern")
    for token in {s for s in secrets if s and len(s) >= 4}:
        if re.search(r"\b" + re.escape(token) + r"\b", scrubbed, flags=re.IGNORECASE):
            raise ValueError("vault note still contains an identity token")


def _identity_secrets(person: asyncpg.Record, handles: list[asyncpg.Record]) -> list[str]:
    values: list[str] = []
    for value in (person["display_name"], person["org"]):
        if value:
            values.append(value)
            values.extend(t for t in re.findall(r"[A-Za-z0-9]+", value) if len(t) >= 3)
    for h in handles:
        handle = h["handle"] or ""
        if not handle:
            continue
        values.append(handle)
        local = handle.split("@", 1)[0]
        values.extend(t for t in re.findall(r"[A-Za-z0-9]+", local) if len(t) >= 3)
    return values


def _short_id(person_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", person_id)[:8]


async def _related_notes(
    conn: asyncpg.Connection, person_id: str
) -> list[dict[str, Any]]:
    """Hidden vault links: related person notes this note should reference.

    Signals, in deterministic order: accepted/open graph candidates (knows,
    merge_person), direct co-participation in episodes, then co-topic
    similarity between person embeddings. Only persons whose note already
    exists in ``vault_exports`` can be linked — a wiki-link to a note that is
    not there would be a dead link. The result carries no names: vault notes
    are PII-redacted, so related notes are referenced by their structural
    short ids only.
    """
    related: dict[str, list[str]] = {}  # other_person_id -> evidence labels

    graph_rows = await conn.fetch(
        """SELECT src_id::text AS other_id, rel
           FROM link_candidates
           WHERE status IN ('open','accepted') AND rel IN ('knows','merge_person')
             AND dst_type = 'person' AND src_type = 'person' AND src_id = $1::uuid
           UNION ALL
           SELECT dst_id::text, rel
           FROM link_candidates
           WHERE status IN ('open','accepted') AND rel IN ('knows','merge_person')
             AND src_type = 'person' AND src_type = 'person' AND dst_id = $1::uuid
           UNION ALL
           SELECT dst_id::text, rel
           FROM link_candidates
           WHERE status IN ('open','accepted') AND rel = 'knows'
             AND src_type = 'person' AND src_id = $1::uuid
           UNION ALL
           SELECT src_id::text, rel
           FROM link_candidates
           WHERE status IN ('open','accepted') AND rel = 'knows'
             AND dst_type = 'person' AND dst_id = $1::uuid""",
        person_id,
    )
    for r in graph_rows:
        other = str(r["other_id"])
        if other and other != person_id:
            related.setdefault(other, []).append(f"graph: {r['rel']}")

    # Co-participants: episodes where BOTH persons are participants.
    co_rows = await conn.fetch(
        """SELECT DISTINCT other.person_id::text AS other_id
           FROM episodes e
           CROSS JOIN LATERAL unnest(e.participant_ids) AS other(person_id)
           WHERE $1::uuid = ANY(e.participant_ids)
             AND other.person_id <> $1::uuid
           LIMIT 20""",
        person_id,
    )
    for r in co_rows:
        related.setdefault(str(r["other_id"]), []).append("co-participant")

    co_topic = []
    try:
        from crm_mcp.semantic import similar_persons

        co_topic = await similar_persons(conn, person_id, max_cosine_distance=0.30, limit=5)
    except Exception:
        co_topic = []  # embeddings absent: skip the semantic signal
    for row in co_topic:
        related.setdefault(str(row["person_id"]), []).append(
            f"topic similarity {1.0 - row['distance']:.2f}"
        )

    if not related:
        return []

    others = list(related.keys())
    note_rows = await conn.fetch(
        """SELECT DISTINCT ON (person_id)
                  person_id::text AS person_id, note_path
           FROM vault_exports
           WHERE person_id = ANY($1::uuid[])
           ORDER BY person_id, exported_at DESC""",
        others,
    )
    have_notes = {r["person_id"]: r["note_path"] for r in note_rows}

    out: list[dict[str, Any]] = []
    for other, labels in related.items():
        note_path = have_notes.get(other)
        if not note_path:
            continue  # never link to a note that does not exist
        stem = note_path.rsplit("/", 1)[-1][:-3] if note_path.endswith(".md") else note_path
        out.append({
            "other_person_id": other,
            "short_id": _short_id(other),
            "wiki_link": stem,
            "evidence": "; ".join(dict.fromkeys(labels)) or "related",
        })
        if len(out) >= 5:
            break
    return out


def build_frontmatter(title: str, created: str, person_id: str, source_ids: list[str],
                      note_path: str | None = None) -> str:
    """Schema v2.1 frontmatter for a CIRM promotion report.

    Key order is unchanged from v0.2.1 so existing notes keep their content
    hash. Extra keys (title, category, topics, sources, source_checked_at) are
    CIRM provenance that Schema v2 permits. Fails closed if the result would
    not be conformant at `note_path`.
    """
    sources = source_ids or [f"cirm://person/{person_id}"]
    fm = {
        "type": "report",
        "created": created,
        "domain": "knowledge",
        "status": "active",
        "tags": ["cirm", "crm-promotion", AUTHORSHIP_TAG],
    }
    schema_v2.assert_conformant(fm, note_path or f"{REPORT_PREFIX}{created}-CIRM.md")
    lines = [
        "---",
        f'title: "{title}"',
        f"type: {fm['type']}",
        "category: cirm-promotion",
        f"created: {fm['created']}",
        f"domain: {fm['domain']}",
        f"status: {fm['status']}",
        "topics: [cirm, crm, relationship-memory]",
        "sources:",
    ]
    lines.extend(f'  - "{s}"' for s in sources)
    lines.extend([
        f"source_checked_at: {created}",
        f"tags: [{', '.join(fm['tags'])}]",
        "---",
    ])
    return "\n".join(lines)


async def build_note(conn: asyncpg.Connection, person_id: str,
                     created: str | None = None) -> dict[str, Any]:
    created = created or datetime.now(timezone.utc).date().isoformat()
    person = await conn.fetchrow(
        "SELECT id, display_name, org FROM persons WHERE id=$1 AND merged_into IS NULL",
        person_id,
    )
    if not person:
        raise ValueError(f"person {person_id} not found")
    handles = await conn.fetch(
        "SELECT channel, handle FROM handles WHERE person_id=$1", person_id
    )
    memories = await conn.fetch(
        """SELECT id, content, kind, epistemic, source_message_ids
           FROM memories
           WHERE person_id=$1
             AND epistemic IN ('verified','stated')
             AND (expires_at IS NULL OR expires_at > now())
             AND superseded_by IS NULL
           ORDER BY created_at DESC LIMIT 20""",
        person_id,
    )
    commitments = await conn.fetch(
        """SELECT id, what, direction, due_date, status
           FROM commitments WHERE owner_person=$1 AND status='open'
           ORDER BY due_date NULLS LAST, created_at LIMIT 10""",
        person_id,
    )
    related = await _related_notes(conn, person_id)

    identity = _identity_secrets(person, handles)
    other_facts = [m["content"] for m in memories] + [c["what"] for c in commitments]

    sid = _short_id(person_id)
    title = f"CIRM Person Brief — {sid}"
    path = f"{REPORT_PREFIX}{created}-CIRM-Person-{sid}.md"
    source_ids: list[str] = []
    lines = [
        build_frontmatter(title, created, person_id, [f"cirm://person/{person_id}"], path),
        "",
        f"# {title}",
        "",
        f"> Curated, PII-redacted promotion from CIRM on {created}. "
        "Names, organisations, handles, emails and phone numbers are removed. "
        "Source IDs point back to the local CIRM database.",
        "",
        "## Curated facts",
    ]
    if memories:
        for m in memories:
            msg_ids = ", ".join(str(x) for x in (m["source_message_ids"] or [])) or "none"
            source_ids.append(str(m["id"]))
            # Exclude this fact's own text; redact it only against identity tokens
            # and OTHER facts so a curated fact survives into the note.
            secrets = identity + [t for t in other_facts if t != m["content"]]
            safe = _redact(m["content"], secrets)
            lines.append(f"- {safe} (memory `{m['id']}`, epistemic `{m['epistemic']}`, messages: {msg_ids})")
    else:
        lines.append("- No promotion-eligible memories yet.")
    lines.extend(["", "## Open commitments"])
    if commitments:
        for c in commitments:
            secrets = identity + [t for t in other_facts if t != c["what"]]
            lines.append(f"- {_redact(c['what'], secrets)} (commitment `{c['id']}`, {c['direction']}, due {c['due_date'] or 'unset'})")
    else:
        lines.append("- None.")
    # Hidden links: wiki-links to related CIRM notes that were not obvious
    # before (co-participation, accepted graph candidates, co-topic). Only
    # structural short ids — names stay redacted.
    lines.extend(["", "## Hidden links (related CIRM notes)"])
    if related:
        for item in related:
            lines.append(
                f"- [[{item['wiki_link']}|CIRM brief {item['short_id']}]] — {item['evidence']}"
            )
    else:
        lines.append("- None yet.")
    lines.extend([
        "",
        "## Provenance",
        f"- CIRM person: `{person_id}`",
        f"- Eligible memories: {len(memories)}",
        f"- Open commitments: {len(commitments)}",
        f"- Hidden links: {len(related)}",
        "- Direction: CIRM → vault only. Reverse/RAG ingestion of the raw ledger is absent.",
        "- Approval: Notion-gated; this note was written only after a human approval.",
        "",
    ])
    content = "\n".join(lines)
    related_sids = tuple(item["short_id"] for item in related)
    _assert_no_pii(content, identity, structural=(sid, *related_sids))
    return {
        "person_id": person_id,
        "note_path": path,
        "created": created,
        "content": content,
        "content_hash": hashlib.sha256(content.encode()).hexdigest(),
        "source_ids": source_ids,
        "counts": {"memories": len(memories), "commitments": len(commitments),
                   "handles_redacted": len(handles),
                   "hidden_links": len(related)},
    }


def write_note(note_path: str, content: str, content_hash: str) -> str:
    if not note_path.startswith(REPORT_PREFIX) or ".." in note_path:
        raise ValueError(f"unsafe note path {note_path!r}")
    target = VAULT_ROOT / note_path
    if target.exists():
        existing = target.read_text(encoding="utf-8")
        if hashlib.sha256(existing.encode()).hexdigest() == content_hash:
            return "existing"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)
    return "written"
