"""Approval gate: submit write requests to Notion, verify a human decision,
execute the gated action, and record a full audit ledger row — atomically.

Notion properties are display and a human-decision channel. The executed
payload is the locally stored one, bound by payload_hash and
precondition_hash. The integration token cannot self-approve: a decision is
accepted only when the card's last editor is a human who is not the bot, and
(for approvals) that same person is recorded in Approved By.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

import asyncpg

from crm_mcp.notion import NotionClient
from crm_mcp.redact import assert_card_has_no_pii, canonical_hash


TOOL_STATUSES = {"pending", "approved", "rejected"}


@dataclass
class ApprovalResult:
    request_id: str
    status: str                 # pending | approved | rejected | error
    approval_token: str         # Notion page ID
    url: str
    approved_by: Optional[str] = None
    result: Optional[dict[str, Any]] = None
    message: str = ""
    payload_hash: Optional[str] = None
    precondition_hash: Optional[str] = None
    approver_is_human: bool = False
    self_approved: bool = False
    last_edited_by: Optional[str] = None
    foreign_card: bool = False
    card_request_id: Optional[str] = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_request_id(tool: str) -> str:
    return f"{tool}:{uuid.uuid4().hex}"


def parse_json(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value) if value else None
    return value


def assess_decision(
    decision: ApprovalResult,
    *,
    expected_request_id: str,
    expected_payload_hash: Optional[str],
    expected_precondition_hash: Optional[str],
) -> tuple[str, str]:
    """Return ``(status, message)`` for a Notion decision bound to the ledger.

    Hash and provenance mismatches fail closed even while the card is still
    pending, so a tampered card cannot be finalized later.
    """
    if decision.foreign_card:
        return "error", "notion card was not created by this integration in the approvals database"
    if not expected_payload_hash or not expected_precondition_hash:
        return "error", "ledger is missing payload or precondition hash"
    card_rid = (decision.card_request_id or "").strip()
    if card_rid != expected_request_id:
        return "error", "notion request id does not match the ledger"
    if (decision.payload_hash or "") != expected_payload_hash:
        return "error", "notion payload hash does not match the ledger"
    if (decision.precondition_hash or "") != expected_precondition_hash:
        return "error", "notion precondition hash does not match the ledger"

    status = (decision.status or "pending").lower()
    if status == "approved":
        if decision.self_approved:
            return "error", "integration token cannot self-approve"
        if not decision.approver_is_human or not decision.approved_by:
            return "error", "approved but no human approver recorded — refusing to write"
        if decision.last_edited_by and decision.approved_by != decision.last_edited_by:
            return "error", "approver does not match the user who edited the card"
        return "approved", "human approval verified"
    if status == "rejected":
        if decision.self_approved or not decision.approver_is_human:
            return "error", "integration token cannot decide an approval"
        return "rejected", "rejected by human — no write performed"
    if status == "pending":
        return "pending", "still pending"
    return "error", f"invalid decision status {status}"


async def _record_terminal(
    conn: asyncpg.Connection,
    request_id: str,
    *,
    status: str,
    result: str,
    error_message: Optional[str] = None,
    approved_by: Optional[str] = None,
    after_state: Optional[dict[str, Any]] = None,
) -> None:
    """Move a pending ledger row to a terminal state. No-op if it already moved."""
    await conn.execute(
        """UPDATE approvals
           SET status=$2, result=$3, error_message=$4, approved_by=COALESCE($5, approved_by),
               after_state=COALESCE($6, after_state), updated_at=$7
           WHERE request_id=$1 AND status='pending'""",
        request_id, status, result, error_message, approved_by,
        json.dumps(after_state, default=str) if after_state is not None else None,
        _now(),
    )


def _replay_result(
    existing: asyncpg.Record,
    *,
    tool: str,
    payload_hash: Optional[str],
    precondition_hash: Optional[str],
    message: str,
) -> ApprovalResult:
    """Return the stored request, or an error if this call is a different operation.

    A reused request_id must not be treated as approval to run a new payload.
    The original ledger row is left unchanged.
    """
    mismatch = (
        existing["tool"] != tool
        or not existing["payload_hash"]
        or not existing["precondition_hash"]
        or existing["payload_hash"] != payload_hash
        or existing["precondition_hash"] != precondition_hash
    )
    if mismatch:
        return ApprovalResult(
            request_id=existing["request_id"],
            status="error",
            approval_token=existing["approval_token"],
            url=existing["notion_url"] or "",
            payload_hash=existing["payload_hash"],
            precondition_hash=existing["precondition_hash"],
            message="request_id replay does not match the stored tool or payload",
        )
    return ApprovalResult(
        request_id=existing["request_id"],
        status=existing["status"],
        approval_token=existing["approval_token"],
        url=existing["notion_url"] or "",
        payload_hash=existing["payload_hash"],
        precondition_hash=existing["precondition_hash"],
        message=message,
    )


async def submit_for_approval(
    conn: asyncpg.Connection,
    notion: NotionClient,
    *,
    tool: str,
    agent: str,
    payload: dict[str, Any],
    prompt: str,
    before_state: Optional[dict[str, Any]] = None,
    request_id: Optional[str] = None,
    card_payload: Optional[dict[str, Any]] = None,
    card_prompt: Optional[str] = None,
    card_before: Optional[dict[str, Any]] = None,
    identity_secrets: Optional[list[str]] = None,
    text_secrets: Optional[list[str]] = None,
    payload_hash: Optional[str] = None,
    precondition_hash: Optional[str] = None,
) -> ApprovalResult:
    """Create the Notion approval card and record a pending audit row.

    The card receives only the redacted view. The ledger stores the operational
    payload plus the hashes that finalize will verify. Idempotent: a repeated
    request_id returns the existing row rather than creating a duplicate card.
    """
    request_id = request_id or new_request_id(tool)
    existing = await conn.fetchrow(
        "SELECT * FROM approvals WHERE request_id = $1", request_id
    )
    if existing:
        return _replay_result(
            existing, tool=tool, payload_hash=payload_hash,
            precondition_hash=precondition_hash,
            message="existing request (idempotent replay)",
        )

    if card_payload is None or card_prompt is None or not payload_hash or not precondition_hash:
        raise ValueError("approval submit requires a redacted card and integrity hashes")
    assert_card_has_no_pii(
        card_payload, card_prompt, card_before,
        identity=identity_secrets, texts=text_secrets,
    )
    # Bind the hashes onto the card view after the structural check. They are
    # not PII; repeating them in the body keeps the header and the JSON aligned.
    card_body = {
        **card_payload,
        "payload_hash": payload_hash,
        "precondition_hash": precondition_hash,
    }
    assert_card_has_no_pii(
        card_body, card_prompt, card_before,
        identity=identity_secrets, texts=text_secrets,
    )

    card = await notion.create_approval_card(
        tool=tool, agent=agent, request_id=request_id,
        payload=card_body, prompt=card_prompt, before_state=card_before,
        payload_hash=payload_hash, precondition_hash=precondition_hash,
    )
    page_id = card["page_id"]
    try:
        await conn.execute(
            """INSERT INTO approvals
               (tool, agent, approval_token, payload, result, status,
                request_id, before_state, notion_url, updated_at,
                payload_hash, precondition_hash)
               VALUES ($1,$2,$3,$4,$5,'pending',$6,$7,$8,$9,$10,$11)""",
            tool, agent, page_id, json.dumps(payload, default=str),
            "pending", request_id,
            json.dumps(before_state, default=str) if before_state is not None else None,
            card["url"], _now(), payload_hash, precondition_hash,
        )
    except Exception:
        row = await conn.fetchrow("SELECT * FROM approvals WHERE request_id = $1", request_id)
        if row:
            return _replay_result(
                row, tool=tool, payload_hash=payload_hash,
                precondition_hash=precondition_hash,
                message="existing request (concurrent replay)",
            )
        raise
    return ApprovalResult(
        request_id=request_id, status="pending",
        approval_token=page_id, url=card["url"],
        payload_hash=payload_hash, precondition_hash=precondition_hash,
        message="approval required — open the Notion card and set Status to approved",
    )


async def read_decision(notion: NotionClient, approval: ApprovalResult) -> ApprovalResult:
    """Fetch the current decision from Notion, including integrity metadata."""
    decision = await notion.read_decision(approval.approval_token)
    return ApprovalResult(
        request_id=approval.request_id,
        status=(decision.get("status") or "pending").lower(),
        approval_token=approval.approval_token,
        url=decision.get("url") or approval.url,
        approved_by=decision.get("approved_by"),
        payload_hash=decision.get("payload_hash"),
        precondition_hash=decision.get("precondition_hash"),
        approver_is_human=bool(decision.get("approver_is_human")),
        self_approved=bool(decision.get("self_approved")),
        last_edited_by=decision.get("last_edited_by"),
        foreign_card=bool(decision.get("foreign_card")),
        card_request_id=decision.get("request_id"),
        message=f"Notion status={decision.get('status')}",
    )


async def wait_for_approval(
    notion: NotionClient,
    approval: ApprovalResult,
    *,
    timeout_seconds: float = 120.0,
    poll_interval: float = 5.0,
) -> ApprovalResult:
    """Poll Notion until a human sets Status or the bounded timeout elapses."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        decision = await read_decision(notion, approval)
        if decision.status in ("approved", "rejected"):
            return decision
        if loop.time() >= deadline:
            return ApprovalResult(
                request_id=approval.request_id, status="pending",
                approval_token=approval.approval_token, url=approval.url,
                payload_hash=approval.payload_hash,
                precondition_hash=approval.precondition_hash,
                message=f"timed out after {timeout_seconds:.0f}s waiting for human approval",
            )
        await asyncio.sleep(poll_interval)


async def finalize(
    conn: asyncpg.Connection,
    notion: NotionClient,
    approval: ApprovalResult,
    *,
    executor: Callable[[asyncpg.Connection], Awaitable[dict[str, Any]]],
    before_state: Optional[dict[str, Any]] = None,
) -> ApprovalResult:
    """Verify the human decision and the ledger hashes, then execute.

    The executor and the success audit row share one transaction. A rejection
    records the rejection and performs no write. Integrity failures and
    executor refusals record an error row and perform no write.
    """
    del before_state  # ledger already holds the submit-time snapshot
    row = await conn.fetchrow(
        "SELECT * FROM approvals WHERE request_id=$1", approval.request_id
    )
    if not row:
        return ApprovalResult(
            request_id=approval.request_id, status="error",
            approval_token=approval.approval_token, url=approval.url,
            message=f"request {approval.request_id} not found",
        )
    if row["status"] != "pending":
        return ApprovalResult(
            request_id=approval.request_id, status=row["status"],
            approval_token=row["approval_token"], url=row["notion_url"] or approval.url,
            payload_hash=row["payload_hash"], precondition_hash=row["precondition_hash"],
            message="already finalized",
        )

    if approval.status == "pending" or approval.card_request_id is None:
        approval = await read_decision(notion, approval)

    verdict, message = assess_decision(
        approval,
        expected_request_id=row["request_id"],
        expected_payload_hash=row["payload_hash"],
        expected_precondition_hash=row["precondition_hash"],
    )
    stored_payload = parse_json(row["payload"])
    if verdict != "error" and canonical_hash(stored_payload) != row["payload_hash"]:
        verdict, message = "error", "ledger payload hash mismatch — refusing"

    if verdict == "error":
        await _record_terminal(
            conn, approval.request_id, status="error",
            result=f"error: {message[:180]}", error_message=message[:500],
        )
        return ApprovalResult(
            request_id=approval.request_id, status="error",
            approval_token=approval.approval_token, url=approval.url,
            payload_hash=row["payload_hash"], precondition_hash=row["precondition_hash"],
            message=message,
        )

    if verdict == "rejected":
        await _record_terminal(
            conn, approval.request_id, status="rejected", result="rejected",
        )
        await notion.mark_consumed(approval.approval_token, "rejected")
        return ApprovalResult(
            request_id=approval.request_id, status="rejected",
            approval_token=approval.approval_token, url=approval.url,
            payload_hash=row["payload_hash"], precondition_hash=row["precondition_hash"],
            message=message,
        )

    if verdict != "approved":
        return ApprovalResult(
            request_id=approval.request_id, status="pending",
            approval_token=approval.approval_token, url=approval.url,
            payload_hash=row["payload_hash"], precondition_hash=row["precondition_hash"],
            message=message,
        )

    try:
        async with conn.transaction():
            after_state = await executor(conn)
            updated = await conn.execute(
                """UPDATE approvals
                   SET status='approved', result='success', after_state=$2,
                       approved_by=$3, updated_at=$4
                   WHERE request_id=$1""",
                approval.request_id,
                json.dumps(after_state, default=str),
                approval.approved_by, _now(),
            )
            if updated != "UPDATE 1":
                raise ValueError("approval row was not updated; refusing to commit the write")
    except Exception as exc:
        await _record_terminal(
            conn, approval.request_id, status="error",
            result=f"error: {type(exc).__name__}", error_message=str(exc)[:500],
        )
        return ApprovalResult(
            request_id=approval.request_id, status="error",
            approval_token=approval.approval_token, url=approval.url,
            payload_hash=row["payload_hash"], precondition_hash=row["precondition_hash"],
            message=str(exc)[:500],
        )
    await notion.mark_consumed(
        approval.approval_token, "success", json.dumps(after_state, default=str)[:500]
    )
    return ApprovalResult(
        request_id=approval.request_id, status="approved",
        approval_token=approval.approval_token, url=approval.url,
        approved_by=approval.approved_by, result=after_state,
        payload_hash=row["payload_hash"], precondition_hash=row["precondition_hash"],
        message="write executed and audited",
    )


async def execute_gated_write(
    conn: asyncpg.Connection,
    notion: NotionClient,
    *,
    tool: str,
    agent: str,
    payload: dict[str, Any],
    prompt: str,
    before_state: dict[str, Any],
    executor: Callable[[asyncpg.Connection], Awaitable[dict[str, Any]]],
    mode: str = "submit",
    timeout_seconds: float = 120.0,
    poll_interval: float = 5.0,
    request_id: Optional[str] = None,
    card_payload: Optional[dict[str, Any]] = None,
    card_prompt: Optional[str] = None,
    card_before: Optional[dict[str, Any]] = None,
    identity_secrets: Optional[list[str]] = None,
    text_secrets: Optional[list[str]] = None,
    payload_hash: Optional[str] = None,
    precondition_hash: Optional[str] = None,
) -> ApprovalResult:
    """Submit, optionally wait, then finalize. ``prompt`` is the redacted card prompt."""
    approval = await submit_for_approval(
        conn, notion, tool=tool, agent=agent, payload=payload,
        prompt=card_prompt or prompt, before_state=before_state, request_id=request_id,
        card_payload=card_payload, card_prompt=card_prompt or prompt, card_before=card_before,
        identity_secrets=identity_secrets, text_secrets=text_secrets,
        payload_hash=payload_hash, precondition_hash=precondition_hash,
    )
    if approval.status != "pending":
        return approval
    if mode == "wait":
        approval = await wait_for_approval(
            notion, approval, timeout_seconds=timeout_seconds, poll_interval=poll_interval
        )
        if approval.status == "pending":
            return approval
        return await finalize(conn, notion, approval, executor=executor, before_state=before_state)
    if mode != "submit":
        raise ValueError(f"unknown mode {mode!r} (use 'submit' or 'wait')")
    return approval
