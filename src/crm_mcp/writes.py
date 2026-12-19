"""Approval-gated CRM write tools.

Every write:
  1. validates its preconditions and captures before_state,
  2. submits a redacted Notion approval card plus a hashed ledger row,
  3. on human approval re-checks those preconditions, then executes the write
     and the audit row in one transaction,
  4. on rejection or drift records the outcome and performs no write.

Notion cards carry ids, hashes, counts and redacted summaries. Raw names,
emails, phones, handles and message text stay in the local ledger.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import asyncpg

from crm_mcp.approvals import (
    execute_gated_write,
    finalize,
    new_request_id,
    parse_json,
    read_decision,
)
from crm_mcp.db import database_url
from crm_mcp.notion import NotionClient
from crm_mcp.redact import canonical_hash, sha256_text


_EPISTEMIC_ALLOWED = {"verified", "stated"}


def _notion() -> NotionClient:
    return NotionClient()


def _as_json(row: Optional[asyncpg.Record]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    data = dict(row)
    for key, value in list(data.items()):
        if hasattr(value, "isoformat"):
            data[key] = value.isoformat()
        elif hasattr(value, "hex"):
            data[key] = str(value)
    return data


def _secrets(*values: Any) -> list[str]:
    out: list[str] = []
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            out.append(text)
    return out


def _plan_fingerprint(candidates: list[dict[str, Any]]) -> str:
    rows = []
    for cand in candidates:
        rows.append({
            "contact_id": int(cand["contact_id"]),
            "person_id": str(cand["person_id"]),
            "match_method": str(cand["match_method"]),
            "confidence": f"{float(cand['confidence']):.2f}",
        })
    rows.sort(key=lambda row: (row["contact_id"], row["person_id"], row["match_method"]))
    return canonical_hash(rows)


# ---------------------------------------------------------------------------
# submit-time preconditions (re-checked at finalize; fail closed on drift)
# ---------------------------------------------------------------------------

def _validate_log_interaction(payload: dict[str, Any]) -> None:
    if not payload.get("person_id"):
        raise ValueError("person_id is required")
    if not str(payload.get("content") or "").strip():
        raise ValueError("content must be non-empty")
    if payload.get("epistemic", "stated") not in _EPISTEMIC_ALLOWED:
        raise ValueError("epistemic must be verified or stated")


def _validate_resolve_commitment(payload: dict[str, Any]) -> None:
    if not payload.get("commitment_id"):
        raise ValueError("commitment_id is required")
    if payload.get("status") not in ("done", "cancelled"):
        raise ValueError("status must be done or cancelled")


def _validate_merge_persons(payload: dict[str, Any]) -> None:
    if not payload.get("source_person_id") or not payload.get("target_person_id"):
        raise ValueError("source_person_id and target_person_id are required")
    if payload["source_person_id"] == payload["target_person_id"]:
        raise ValueError("cannot merge a person into itself")


def _validate_correct_memory(payload: dict[str, Any]) -> None:
    if not payload.get("memory_id"):
        raise ValueError("memory_id is required")
    if not str(payload.get("correction") or "").strip():
        raise ValueError("correction must be non-empty")


async def snapshot_preconditions(conn: asyncpg.Connection, tool: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Live precondition snapshot. Raises if the write is already illegal."""
    if tool == "log_interaction":
        _validate_log_interaction(payload)
        person = await conn.fetchrow(
            "SELECT id, merged_into FROM persons WHERE id=$1", payload["person_id"]
        )
        if not person or person["merged_into"]:
            raise ValueError(f"person {payload['person_id']} not found")
        return {
            "tool": tool,
            "person_id": str(person["id"]),
            "active": True,
            "content_sha256": sha256_text(str(payload["content"])),
            "epistemic": payload.get("epistemic", "stated"),
            "retention_class": payload.get("retention_class", "persistent"),
            "channel": payload.get("channel"),
        }
    if tool == "resolve_commitment":
        _validate_resolve_commitment(payload)
        row = await conn.fetchrow(
            "SELECT id, status, what FROM commitments WHERE id=$1", payload["commitment_id"]
        )
        if not row:
            raise ValueError(f"commitment {payload['commitment_id']} not found")
        if row["status"] != "open":
            raise ValueError(f"commitment is {row['status']}, expected open")
        return {
            "tool": tool,
            "commitment_id": str(row["id"]),
            "status": "open",
            "what_sha256": sha256_text(row["what"] or ""),
            "target_status": payload["status"],
        }
    if tool == "merge_persons":
        _validate_merge_persons(payload)
        src = await conn.fetchrow(
            "SELECT id, merged_into FROM persons WHERE id=$1", payload["source_person_id"]
        )
        tgt = await conn.fetchrow(
            "SELECT id, merged_into FROM persons WHERE id=$1", payload["target_person_id"]
        )
        if not src or not tgt:
            raise ValueError("both persons must exist")
        if src["merged_into"]:
            raise ValueError(f"source person already merged into {src['merged_into']}")
        if tgt["merged_into"]:
            raise ValueError("target person is itself merged")
        return {
            "tool": tool,
            "source": str(src["id"]),
            "target": str(tgt["id"]),
            "source_active": True,
            "target_active": True,
        }
    if tool == "correct_memory":
        _validate_correct_memory(payload)
        row = await conn.fetchrow("SELECT id, content, superseded_by FROM memories WHERE id=$1", payload["memory_id"])
        if not row:
            raise ValueError(f"memory {payload['memory_id']} not found")
        if row["superseded_by"]:
            raise ValueError(f"memory {payload['memory_id']} already superseded")
        return {
            "tool": tool,
            "memory_id": str(row["id"]),
            "original_sha256": sha256_text(row["content"] or ""),
            "epistemic": payload.get("epistemic", "verified"),
        }
    if tool == "enrich_contacts":
        from crm_mcp.contacts import build_plan

        source = payload.get("source") or "all"
        plan = await build_plan(conn, None if source == "all" else source)
        return {
            "tool": tool,
            "source": source,
            "plan_hash": _plan_fingerprint(plan["candidates"]),
            "candidate_count": len(plan["candidates"]),
        }
    if tool == "export_to_vault":
        from crm_mcp.vault_export import build_note

        note = await build_note(conn, payload["person_id"], payload.get("created"))
        return {
            "tool": tool,
            "person_id": str(payload["person_id"]),
            "content_hash": note["content_hash"],
            "note_path": note["note_path"],
            "memories": note["counts"]["memories"],
            "commitments": note["counts"]["commitments"],
        }
    if tool == "register_entity":
        from crm_mcp.graph import node_name

        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("name must be non-empty")
        entity_type = payload.get("entity_type")
        if entity_type not in ("org", "project"):
            raise ValueError("entity_type must be org or project")
        org_id = payload.get("organization_id") or None
        if entity_type == "org" and org_id:
            raise ValueError("organization_id applies only to a project")
        if org_id:
            await node_name(conn, "org", org_id)
        return {
            "tool": tool,
            "entity_type": entity_type,
            "name_sha256": sha256_text(name),
            "organization_id": str(org_id) if org_id else None,
        }
    if tool == "assert_edge":
        from crm_mcp.graph import (
            active_edge_id,
            node_name,
            validate_epistemic,
            validate_relation,
        )

        validate_relation(
            payload["src_type"], payload["dst_type"], payload["rel"],
            payload["src_id"], payload["dst_id"],
        )
        validate_epistemic(payload.get("epistemic", "stated"))
        await node_name(conn, payload["src_type"], payload["src_id"])
        await node_name(conn, payload["dst_type"], payload["dst_id"])
        supersedes = payload.get("supersedes_edge_id")
        if supersedes is not None:
            old = await conn.fetchrow(
                "SELECT id, superseded_by FROM edges WHERE id=$1", int(supersedes)
            )
            if not old or old["superseded_by"] is not None:
                raise ValueError(f"edge {supersedes} is not an active edge")
        else:
            existing = await active_edge_id(
                conn, payload["src_type"], payload["src_id"],
                payload["dst_type"], payload["dst_id"], payload["rel"],
            )
            if existing is not None:
                raise ValueError(f"active edge already exists ({existing}); supersede it to correct")
        return {
            "tool": tool,
            "src_type": payload["src_type"],
            "src_id": str(payload["src_id"]),
            "dst_type": payload["dst_type"],
            "dst_id": str(payload["dst_id"]),
            "rel": payload["rel"],
            "epistemic": payload.get("epistemic", "stated"),
            "supersedes_edge_id": int(supersedes) if supersedes is not None else None,
        }
    raise ValueError(f"unknown tool {tool!r}")


async def execute_approved(
    conn: asyncpg.Connection,
    tool: str,
    payload: dict[str, Any],
    precondition_hash: str,
) -> dict[str, Any]:
    """Re-check submit-time preconditions, then mutate. Raises on drift."""
    current = await snapshot_preconditions(conn, tool, payload)
    if canonical_hash(current) != precondition_hash:
        raise ValueError(f"{tool} preconditions changed since approval — refusing stale write")
    return await _mutate(conn, tool, payload)


async def _mutate(conn: asyncpg.Connection, tool: str, payload: dict[str, Any]) -> dict[str, Any]:
    if tool == "log_interaction":
        expires = None
        if payload.get("retention_class") == "casual":
            expires = datetime.now(timezone.utc) + timedelta(days=90)
        memory_id = await conn.fetchval(
            """INSERT INTO memories
               (person_id, content, kind, epistemic, retention_class, expires_at, source_message_ids)
               VALUES ($1,$2,'relational',$3,$4,$5,'{}') RETURNING id""",
            payload["person_id"], payload["content"],
            payload.get("epistemic", "stated"),
            payload.get("retention_class", "persistent"), expires,
        )
        return {"memory_id": str(memory_id), "person_id": str(payload["person_id"])}
    if tool == "resolve_commitment":
        await conn.execute(
            "UPDATE commitments SET status=$2, resolved_at=now() WHERE id=$1 AND status='open'",
            payload["commitment_id"], payload["status"],
        )
        still_open = await conn.fetchval(
            "SELECT status FROM commitments WHERE id=$1", payload["commitment_id"]
        )
        if still_open != payload["status"]:
            raise ValueError("commitment changed during finalize — refusing stale write")
        return {"commitment_id": str(payload["commitment_id"]), "status": payload["status"]}
    if tool == "merge_persons":
        await conn.execute(
            "UPDATE persons SET merged_into=$2 WHERE id=$1 AND merged_into IS NULL",
            payload["source_person_id"], payload["target_person_id"],
        )
        merged = await conn.fetchval(
            "SELECT merged_into FROM persons WHERE id=$1", payload["source_person_id"]
        )
        if str(merged) != str(payload["target_person_id"]):
            raise ValueError("source person changed during finalize — refusing stale write")
        await conn.execute(
            """UPDATE handles SET person_id=$2
               WHERE person_id=$1
                 AND NOT EXISTS (
                   SELECT 1 FROM handles h2
                   WHERE h2.person_id=$2 AND h2.channel=handles.channel
                     AND h2.handle=handles.handle)""",
            payload["source_person_id"], payload["target_person_id"],
        )
        return {
            "source_person_id": str(payload["source_person_id"]),
            "target_person_id": str(payload["target_person_id"]),
        }
    if tool == "correct_memory":
        old = await conn.fetchrow(
            "SELECT * FROM memories WHERE id=$1 AND superseded_by IS NULL", payload["memory_id"]
        )
        if not old:
            raise ValueError(f"memory {payload['memory_id']} already superseded")
        new_id = await conn.fetchval(
            """INSERT INTO memories
               (person_id, content, kind, epistemic, retention_class, source_message_ids, episode_id)
               VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING id""",
            old["person_id"], payload["correction"], old["kind"],
            payload.get("epistemic", "verified"), old["retention_class"],
            old["source_message_ids"], old["episode_id"],
        )
        await conn.execute(
            "UPDATE memories SET superseded_by=$2 WHERE id=$1 AND superseded_by IS NULL",
            payload["memory_id"], new_id,
        )
        return {"original_memory_id": str(payload["memory_id"]), "new_memory_id": str(new_id)}
    if tool == "enrich_contacts":
        from crm_mcp.contacts import apply_candidates, build_plan

        source = payload.get("source") or "all"
        plan = await build_plan(conn, None if source == "all" else source)
        fingerprint = _plan_fingerprint(plan["candidates"])
        if fingerprint != payload.get("plan_hash"):
            raise ValueError("contact plan changed since approval — refuse stale plan")
        return await apply_candidates(conn, plan["candidates"], payload.get("request_id") or "")
    if tool == "export_to_vault":
        return await _execute_vault_export(conn, payload)
    if tool == "register_entity":
        from crm_mcp.graph import register_node

        return await register_node(
            conn,
            entity_type=payload["entity_type"],
            name=payload["name"],
            organization_id=payload.get("organization_id"),
        )
    if tool == "assert_edge":
        from crm_mcp.graph import insert_edge

        supersedes = payload.get("supersedes_edge_id")
        return await insert_edge(
            conn,
            src_type=payload["src_type"],
            src_id=payload["src_id"],
            dst_type=payload["dst_type"],
            dst_id=payload["dst_id"],
            rel=payload["rel"],
            epistemic=payload.get("epistemic", "stated"),
            supersedes_edge_id=int(supersedes) if supersedes is not None else None,
            source_memory_id=payload.get("source_memory_id"),
            source_episode_id=payload.get("source_episode_id"),
        )
    raise ValueError(f"unknown tool {tool!r}")


async def _execute_vault_export(conn: asyncpg.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    """Rebuild, verify and write an approved vault promotion. Idempotent."""
    from crm_mcp.vault_export import build_note, write_note

    person_id = payload["person_id"]
    note = await build_note(conn, person_id, payload.get("created"))
    if note["content_hash"] != payload.get("content_hash"):
        raise ValueError("CIRM content changed since approval — refuse stale export")
    if note["note_path"] != payload.get("note_path"):
        raise ValueError("CIRM note path changed since approval — refuse stale export")
    existing = await conn.fetchrow(
        "SELECT note_path, content_hash FROM vault_exports WHERE person_id=$1 AND content_hash=$2",
        person_id, note["content_hash"],
    )
    if existing:
        return {
            "status": "already_exported",
            "note_path": existing["note_path"],
            "content_hash": existing["content_hash"],
        }
    status = await asyncio.to_thread(
        write_note, note["note_path"], note["content"], note["content_hash"]
    )
    await conn.execute(
        """INSERT INTO vault_exports (person_id, note_path, content_hash, approval_token)
           VALUES ($1,$2,$3,$4)""",
        person_id, note["note_path"], note["content_hash"], payload.get("request_id"),
    )
    return {
        "status": status,
        "note_path": note["note_path"],
        "content_hash": note["content_hash"],
        "counts": note["counts"],
    }


async def _run_gated(
    conn: asyncpg.Connection,
    notion: NotionClient,
    *,
    tool: str,
    agent: str,
    payload: dict[str, Any],
    before_state: dict[str, Any],
    card_payload: dict[str, Any],
    card_prompt: str,
    card_before: dict[str, Any],
    identity_secrets: list[str],
    text_secrets: list[str],
    mode: str,
    timeout_seconds: float,
    poll_interval: float,
    request_id: Optional[str],
) -> dict[str, Any]:
    request_id = request_id or new_request_id(tool)
    payload = {**payload, "request_id": request_id}
    snap = await snapshot_preconditions(conn, tool, payload)
    if tool == "enrich_contacts":
        payload = {**payload, "plan_hash": snap["plan_hash"]}
    pre_hash = canonical_hash(snap)
    pay_hash = canonical_hash(payload)

    async def executor(c: asyncpg.Connection, rid=request_id) -> dict[str, Any]:
        # Execute the ledger row, never the arguments captured by this call.
        # A reused request_id must not swap in a different payload at finalize.
        stored_row = await c.fetchrow(
            "SELECT tool, payload, payload_hash, precondition_hash FROM approvals WHERE request_id=$1",
            rid,
        )
        if not stored_row or not stored_row["precondition_hash"]:
            raise ValueError("ledger is missing a precondition hash")
        stored_payload = parse_json(stored_row["payload"])
        if canonical_hash(stored_payload) != stored_row["payload_hash"]:
            raise ValueError("ledger payload hash mismatch — refusing")
        return await execute_approved(
            c, stored_row["tool"], stored_payload, stored_row["precondition_hash"]
        )

    result = await execute_gated_write(
        conn, notion, tool=tool, agent=agent, payload=payload,
        prompt=card_prompt, before_state=before_state, executor=executor, mode=mode,
        timeout_seconds=timeout_seconds, poll_interval=poll_interval, request_id=request_id,
        card_payload=card_payload, card_prompt=card_prompt, card_before=card_before,
        identity_secrets=identity_secrets, text_secrets=text_secrets,
        payload_hash=pay_hash, precondition_hash=pre_hash,
    )
    return result.__dict__


# ---------------------------------------------------------------------------
# log_interaction
# ---------------------------------------------------------------------------

async def log_interaction(
    person_id: str,
    channel: str,
    content: str,
    epistemic: str = "stated",
    retention_class: str = "persistent",
    *,
    agent: str = "crm-agent",
    mode: str = "submit",
    timeout_seconds: float = 120.0,
    poll_interval: float = 5.0,
    request_id: Optional[str] = None,
) -> dict[str, Any]:
    """Record a new interaction (memory) after human approval."""
    payload = {
        "person_id": person_id, "channel": channel, "content": content,
        "epistemic": epistemic, "retention_class": retention_class,
    }
    _validate_log_interaction(payload)
    conn = await asyncpg.connect(database_url())
    notion = _notion()
    try:
        person = await conn.fetchrow(
            "SELECT id, display_name, org FROM persons WHERE id = $1", person_id
        )
        if not person:
            raise ValueError(f"person {person_id} not found")
        before = {"person": _as_json(person), "new_memory": payload}
        digest = sha256_text(content)
        card_payload = {
            "person_id": str(person_id),
            "channel": channel,
            "epistemic": epistemic,
            "retention_class": retention_class,
            "content_sha256": digest,
            "content_chars": len(content),
        }
        card_prompt = (
            f"Approve log_interaction for person {person_id} on channel {channel}. "
            f"content_sha256={digest} content_chars={len(content)}. "
            "Raw message text stays in CIRM."
        )
        card_before = {"person_id": str(person_id)}
        return await _run_gated(
            conn, notion, tool="log_interaction", agent=agent, payload=payload,
            before_state=before, card_payload=card_payload, card_prompt=card_prompt,
            card_before=card_before,
            identity_secrets=_secrets(person["display_name"], person["org"]),
            text_secrets=_secrets(content),
            mode=mode, timeout_seconds=timeout_seconds, poll_interval=poll_interval,
            request_id=request_id,
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# resolve_commitment
# ---------------------------------------------------------------------------

async def resolve_commitment(
    commitment_id: str,
    status: str,
    resolution_note: str = "",
    *,
    agent: str = "crm-agent",
    mode: str = "submit",
    timeout_seconds: float = 120.0,
    poll_interval: float = 5.0,
    request_id: Optional[str] = None,
) -> dict[str, Any]:
    """Mark a commitment done/cancelled after human approval."""
    payload = {
        "commitment_id": commitment_id, "status": status,
        "resolution_note": resolution_note,
    }
    _validate_resolve_commitment(payload)
    conn = await asyncpg.connect(database_url())
    notion = _notion()
    try:
        row = await conn.fetchrow("SELECT * FROM commitments WHERE id = $1", commitment_id)
        if not row:
            raise ValueError(f"commitment {commitment_id} not found")
        if row["status"] != "open":
            raise ValueError(f"commitment is {row['status']}, expected open")
        note = resolution_note or ""
        digest = sha256_text(note)
        card_payload = {
            "commitment_id": str(commitment_id),
            "status": status,
            "note_sha256": digest,
            "note_chars": len(note),
        }
        card_prompt = (
            f"Approve resolve_commitment {commitment_id} -> {status}. "
            f"note_sha256={digest} note_chars={len(note)}. "
            "Commitment text stays in CIRM."
        )
        return await _run_gated(
            conn, notion, tool="resolve_commitment", agent=agent, payload=payload,
            before_state={"commitment": _as_json(row)},
            card_payload=card_payload, card_prompt=card_prompt,
            card_before={"commitment_id": str(commitment_id), "from_status": "open"},
            identity_secrets=[],
            text_secrets=_secrets(row["what"], note),
            mode=mode, timeout_seconds=timeout_seconds, poll_interval=poll_interval,
            request_id=request_id,
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# merge_persons
# ---------------------------------------------------------------------------

async def merge_persons(
    source_person_id: str,
    target_person_id: str,
    *,
    agent: str = "crm-agent",
    mode: str = "submit",
    timeout_seconds: float = 120.0,
    poll_interval: float = 5.0,
    request_id: Optional[str] = None,
) -> dict[str, Any]:
    """Merge duplicate person records after human identity confirmation."""
    payload = {
        "source_person_id": source_person_id,
        "target_person_id": target_person_id,
    }
    _validate_merge_persons(payload)
    conn = await asyncpg.connect(database_url())
    notion = _notion()
    try:
        src = await conn.fetchrow("SELECT * FROM persons WHERE id=$1", source_person_id)
        tgt = await conn.fetchrow("SELECT * FROM persons WHERE id=$1", target_person_id)
        if not src or not tgt:
            raise ValueError("both persons must exist")
        if src["merged_into"]:
            raise ValueError(f"source person already merged into {src['merged_into']}")
        handles = await conn.fetch(
            "SELECT handle FROM handles WHERE person_id = ANY($1::uuid[])",
            [source_person_id, target_person_id],
        )
        card_payload = {
            "source_person_id": str(source_person_id),
            "target_person_id": str(target_person_id),
        }
        card_prompt = (
            f"Approve merge of person {source_person_id} into person {target_person_id}. "
            "Confirm these are the same human. Names stay in CIRM."
        )
        return await _run_gated(
            conn, notion, tool="merge_persons", agent=agent, payload=payload,
            before_state={"source": _as_json(src), "target": _as_json(tgt)},
            card_payload=card_payload, card_prompt=card_prompt, card_before=card_payload,
            identity_secrets=_secrets(
                src["display_name"], src["org"], tgt["display_name"], tgt["org"],
                *[h["handle"] for h in handles],
            ),
            text_secrets=[],
            mode=mode, timeout_seconds=timeout_seconds, poll_interval=poll_interval,
            request_id=request_id,
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# correct_memory  (supersede — never delete)
# ---------------------------------------------------------------------------

async def correct_memory(
    memory_id: str,
    correction: str,
    epistemic: str = "verified",
    *,
    agent: str = "crm-agent",
    mode: str = "submit",
    timeout_seconds: float = 120.0,
    poll_interval: float = 5.0,
    request_id: Optional[str] = None,
) -> dict[str, Any]:
    """Supersede a memory with a correction. Never deletes the original."""
    payload = {"memory_id": memory_id, "correction": correction, "epistemic": epistemic}
    _validate_correct_memory(payload)
    conn = await asyncpg.connect(database_url())
    notion = _notion()
    try:
        row = await conn.fetchrow("SELECT * FROM memories WHERE id=$1", memory_id)
        if not row:
            raise ValueError(f"memory {memory_id} not found")
        if row["superseded_by"]:
            raise ValueError(f"memory {memory_id} already superseded")
        digest = sha256_text(correction)
        card_payload = {
            "memory_id": str(memory_id),
            "epistemic": epistemic,
            "correction_sha256": digest,
            "correction_chars": len(correction),
        }
        card_prompt = (
            f"Approve correct_memory {memory_id}. "
            f"correction_sha256={digest} correction_chars={len(correction)}. "
            "Original and corrected text stay in CIRM."
        )
        return await _run_gated(
            conn, notion, tool="correct_memory", agent=agent, payload=payload,
            before_state={"memory": _as_json(row)},
            card_payload=card_payload, card_prompt=card_prompt,
            card_before={"memory_id": str(memory_id)},
            identity_secrets=[],
            text_secrets=_secrets(row["content"], correction),
            mode=mode, timeout_seconds=timeout_seconds, poll_interval=poll_interval,
            request_id=request_id,
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# export_to_vault
# ---------------------------------------------------------------------------

async def export_to_vault(
    person_id: str,
    *,
    agent: str = "crm-agent",
    mode: str = "submit",
    timeout_seconds: float = 120.0,
    poll_interval: float = 5.0,
    request_id: Optional[str] = None,
) -> dict[str, Any]:
    """Promote curated CIRM facts to one PII-redacted vault note."""
    from crm_mcp.vault_export import build_note

    conn = await asyncpg.connect(database_url())
    notion = _notion()
    try:
        note = await build_note(conn, person_id)
        payload = {
            "person_id": person_id,
            "note_path": note["note_path"],
            "created": note["created"],
            "content_hash": note["content_hash"],
            "counts": note["counts"],
            "source_ids": note["source_ids"],
        }
        person = await conn.fetchrow(
            "SELECT display_name, org FROM persons WHERE id=$1", person_id
        )
        handles = await conn.fetch("SELECT handle FROM handles WHERE person_id=$1", person_id)
        memories = await conn.fetch(
            "SELECT content FROM memories WHERE person_id=$1", person_id
        )
        commitments = await conn.fetch(
            "SELECT what FROM commitments WHERE owner_person=$1", person_id
        )
        card_payload = {
            "person_id": str(person_id),
            "note_path": note["note_path"],
            "created": note["created"],
            "content_hash": note["content_hash"],
            "counts": note["counts"],
        }
        card_prompt = (
            f"Approve CIRM to vault promotion for person {person_id}: "
            f"{note['counts']['memories']} curated fact(s), "
            f"{note['counts']['commitments']} open commitment(s). "
            f"content_hash={note['content_hash']}. "
            "PII-redacted note; raw ledger is never exported."
        )
        return await _run_gated(
            conn, notion, tool="export_to_vault", agent=agent, payload=payload,
            before_state={
                "person_id": str(person_id),
                "counts": note["counts"],
                "content_hash": note["content_hash"],
            },
            card_payload=card_payload, card_prompt=card_prompt,
            card_before={"person_id": str(person_id), "counts": note["counts"]},
            identity_secrets=_secrets(
                person["display_name"] if person else None,
                person["org"] if person else None,
                *[h["handle"] for h in handles],
            ),
            text_secrets=_secrets(
                *[m["content"] for m in memories],
                *[c["what"] for c in commitments],
            ),
            mode=mode, timeout_seconds=timeout_seconds, poll_interval=poll_interval,
            request_id=request_id,
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# enrich_contacts
# ---------------------------------------------------------------------------

async def enrich_contacts(
    source: str = "all",
    *,
    agent: str = "crm-agent",
    mode: str = "submit",
    timeout_seconds: float = 120.0,
    poll_interval: float = 5.0,
    request_id: Optional[str] = None,
) -> dict[str, Any]:
    """Stage Google/macOS contacts and propose approval-gated CIRM links."""
    from crm_mcp.contacts import build_plan, load_source, stage_records

    records = await asyncio.to_thread(load_source, source)
    conn = await asyncpg.connect(database_url())
    notion = _notion()
    try:
        staged = await stage_records(conn, source, records)
        plan = await build_plan(conn, source if source != "all" else None)
        candidates = plan["candidates"]
        payload = {
            "source": source,
            "staged": staged,
            "candidate_count": len(candidates),
            "candidates": [
                {
                    "contact_id": int(c["contact_id"]),
                    "person_id": str(c["person_id"]),
                    "match_method": c["match_method"],
                    "confidence": f"{float(c['confidence']):.2f}",
                }
                for c in candidates
            ],
        }
        identity: list[str] = []
        texts: list[str] = []
        for rec in records:
            identity.extend(_secrets(getattr(rec, "display_name", None), getattr(rec, "org", None)))
            emails = getattr(rec, "emails", None) or []
            phones = getattr(rec, "phones", None) or []
            identity.extend(_secrets(*emails, *phones))
        card_payload = {
            "source": source,
            "staged": staged,
            "candidate_count": len(candidates),
            "skipped_count": len(plan["skipped"]),
        }
        card_prompt = (
            f"Approve CIRM contact enrichment from {source}: "
            f"{len(candidates)} proposed person link(s), "
            f"{len(plan['skipped'])} ambiguous or unmatched record(s) skipped. "
            "Contact values remain in the local CIRM database."
        )
        return await _run_gated(
            conn, notion, tool="enrich_contacts", agent=agent, payload=payload,
            before_state={
                "staged": staged,
                "candidate_count": len(candidates),
                "skipped_count": len(plan["skipped"]),
            },
            card_payload=card_payload, card_prompt=card_prompt,
            card_before={"candidate_count": len(candidates), "source": source},
            identity_secrets=identity, text_secrets=texts,
            mode=mode, timeout_seconds=timeout_seconds, poll_interval=poll_interval,
            request_id=request_id,
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# knowledge graph (approval-gated; cards carry ids and hashes, not names)
# ---------------------------------------------------------------------------

async def register_entity(
    entity_type: str,
    name: str,
    organization_id: str = "",
    *,
    agent: str = "crm-agent",
    mode: str = "submit",
    timeout_seconds: float = 120.0,
    poll_interval: float = 5.0,
    request_id: Optional[str] = None,
) -> dict[str, Any]:
    """Register an organization or project after human approval."""
    payload = {
        "entity_type": entity_type,
        "name": name,
        "organization_id": organization_id or None,
    }
    conn = await asyncpg.connect(database_url())
    notion = _notion()
    try:
        digest = sha256_text((name or "").strip())
        card_payload = {
            "entity_type": entity_type,
            "name_sha256": digest,
            "name_chars": len((name or "").strip()),
            "organization_id": organization_id or None,
        }
        card_prompt = (
            f"Approve register_entity {entity_type}. "
            f"name_sha256={digest} name_chars={card_payload['name_chars']}. "
            "The name stays in CIRM."
        )
        return await _run_gated(
            conn, notion, tool="register_entity", agent=agent, payload=payload,
            before_state={"entity_type": entity_type, "name_sha256": digest},
            card_payload=card_payload, card_prompt=card_prompt,
            card_before={"entity_type": entity_type},
            identity_secrets=_secrets(name),
            text_secrets=[],
            mode=mode, timeout_seconds=timeout_seconds, poll_interval=poll_interval,
            request_id=request_id,
        )
    finally:
        await conn.close()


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
    *,
    agent: str = "crm-agent",
    mode: str = "submit",
    timeout_seconds: float = 120.0,
    poll_interval: float = 5.0,
    request_id: Optional[str] = None,
) -> dict[str, Any]:
    """Assert a typed knowledge-graph edge after human approval.

    Pass supersedes_edge_id to correct an active edge. The old edge is kept
    and pointed at the new one.
    """
    from crm_mcp.graph import node_name

    payload = {
        "src_type": src_type,
        "src_id": src_id,
        "dst_type": dst_type,
        "dst_id": dst_id,
        "rel": rel,
        "epistemic": epistemic,
        "supersedes_edge_id": supersedes_edge_id or None,
        "source_memory_id": source_memory_id or None,
        "source_episode_id": source_episode_id or None,
    }
    conn = await asyncpg.connect(database_url())
    notion = _notion()
    try:
        src_name = await node_name(conn, src_type, src_id)
        dst_name = await node_name(conn, dst_type, dst_id)
        card_payload = {
            "src_type": src_type,
            "src_id": str(src_id),
            "dst_type": dst_type,
            "dst_id": str(dst_id),
            "rel": rel,
            "epistemic": epistemic,
            "supersedes_edge_id": supersedes_edge_id or None,
        }
        card_prompt = (
            f"Approve assert_edge {src_type}:{src_id} -[{rel}]-> {dst_type}:{dst_id} "
            f"({epistemic}). Names stay in CIRM."
        )
        return await _run_gated(
            conn, notion, tool="assert_edge", agent=agent, payload=payload,
            before_state=card_payload,
            card_payload=card_payload, card_prompt=card_prompt,
            card_before={"rel": rel, "epistemic": epistemic},
            identity_secrets=_secrets(src_name, dst_name),
            text_secrets=[],
            mode=mode, timeout_seconds=timeout_seconds, poll_interval=poll_interval,
            request_id=request_id,
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# finalize_approval
# ---------------------------------------------------------------------------

async def finalize_approval(request_id: str, *, agent: str = "crm-agent") -> dict[str, Any]:
    """Finalize a submitted write once a human decides the Notion card."""
    del agent  # the ledger already names the submitting agent
    conn = await asyncpg.connect(database_url())
    notion = _notion()
    try:
        row = await conn.fetchrow("SELECT * FROM approvals WHERE request_id=$1", request_id)
        if not row:
            raise ValueError(f"request {request_id} not found")
        if row["status"] != "pending":
            return {
                "request_id": request_id,
                "status": row["status"],
                "message": "already finalized",
            }
        payload = parse_json(row["payload"])
        before = parse_json(row["before_state"])
        from crm_mcp.approvals import ApprovalResult
        approval = ApprovalResult(
            request_id=request_id, status="pending",
            approval_token=row["approval_token"], url=row["notion_url"] or "",
            payload_hash=row["payload_hash"], precondition_hash=row["precondition_hash"],
        )
        approval = await read_decision(notion, approval)
        tool = row["tool"]
        pre_hash = row["precondition_hash"]

        async def executor(c: asyncpg.Connection, t=tool, p=payload, h=pre_hash) -> dict[str, Any]:
            if not h:
                raise ValueError("ledger is missing a precondition hash")
            return await execute_approved(c, t, p, h)

        result = await finalize(conn, notion, approval, executor=executor, before_state=before)
        return result.__dict__
    except Exception as exc:
        current = None
        try:
            current = await conn.fetchval(
                "SELECT status FROM approvals WHERE request_id=$1", request_id
            )
        except Exception:
            current = None
        if current and current != "pending":
            return {"request_id": request_id, "status": current, "message": "already finalized"}
        try:
            await conn.execute(
                """UPDATE approvals
                   SET status='error', result=$2, error_message=$3, updated_at=now()
                   WHERE request_id=$1 AND status='pending'""",
                request_id, f"error: {type(exc).__name__}", str(exc)[:500],
            )
        except Exception:
            pass
        if isinstance(exc, ValueError) and "not found" in str(exc):
            raise
        return {"request_id": request_id, "status": "error", "message": str(exc)[:500]}
    finally:
        await conn.close()
