"""Tests for approval-gated writes + audit ledger.

Notion is fully mocked — no real API calls in CI. The DB is the local crm
database (disposable schema via conftest).
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from crm_mcp import approvals, writes
from crm_mcp.notion import NotionClient


# --- helpers ----------------------------------------------------------------

async def make_person(db, name="Ada"):
    return await db.fetchval(
        "INSERT INTO persons (display_name) VALUES ($1) RETURNING id", name
    )


class FakeNotion(NotionClient):
    """In-memory Notion stand-in. Cards can be approved/rejected by the test."""

    def __init__(self):
        self.cards = {}
        self.consumed = []
        self.prompts = {}
        self.payloads = {}
        self.befores = {}
        self._n = 0

    async def create_approval_card(self, *, tool, agent, request_id, payload,
                                   prompt, before_state=None, payload_hash=None,
                                   precondition_hash=None):
        self._n += 1
        pid = f"notion-page-{self._n:03d}"
        self.cards[pid] = {
            "status": "pending", "approved_by": None, "approved_at": None,
            "request_id": request_id, "url": f"https://notion.so/{pid}",
            "payload_hash": payload_hash, "precondition_hash": precondition_hash,
            "self_approved": False, "last_edited_by": None, "last_edited_by_type": None,
            "foreign_card": False,
        }
        self.prompts[pid] = prompt
        self.payloads[pid] = payload
        self.befores[pid] = before_state
        return {"page_id": pid, "url": f"https://notion.so/{pid}"}

    async def read_decision(self, page_id):
        c = self.cards[page_id]
        status = c["status"]
        by = c.get("approved_by")
        self_approved = bool(c.get("self_approved"))
        last = c.get("last_edited_by")
        last_type = c.get("last_edited_by_type")
        if last is None:
            if status in ("approved", "rejected") and not self_approved:
                last = by or "human-user-id"
                last_type = "person"
            else:
                last = "integration-bot"
                last_type = "bot"
        return {
            "status": status,
            "approved_by": by,
            "approved_at": c.get("approved_at"),
            "request_id": c.get("request_id"),
            "url": c.get("url"),
            "payload_hash": c.get("payload_hash"),
            "precondition_hash": c.get("precondition_hash"),
            "last_edited_by": last,
            "approver_is_human": last_type == "person" and not self_approved,
            "self_approved": self_approved and status in ("approved", "rejected"),
            "foreign_card": bool(c.get("foreign_card")),
        }

    async def mark_consumed(self, page_id, result, note=""):
        self.consumed.append((page_id, result))

    def approve(self, page_id, by="human-user-id"):
        self.cards[page_id]["status"] = "approved"
        self.cards[page_id]["approved_by"] = by
        self.cards[page_id]["last_edited_by"] = by
        self.cards[page_id]["last_edited_by_type"] = "person"
        self.cards[page_id]["self_approved"] = False

    def reject(self, page_id, by="human-user-id"):
        self.cards[page_id]["status"] = "rejected"
        self.cards[page_id]["last_edited_by"] = by
        self.cards[page_id]["last_edited_by_type"] = "person"
        self.cards[page_id]["self_approved"] = False

    def forge_approval(self, page_id, by="human-user-id"):
        """Token sets Status and Approved By while remaining the last editor."""
        self.cards[page_id]["status"] = "approved"
        self.cards[page_id]["approved_by"] = by
        self.cards[page_id]["last_edited_by"] = "integration-bot"
        self.cards[page_id]["last_edited_by_type"] = "bot"
        self.cards[page_id]["self_approved"] = True


@pytest.fixture
def notion():
    return FakeNotion()


def patch_notion(fake):
    return patch("crm_mcp.writes._notion", return_value=fake)


# --- log_interaction --------------------------------------------------------

async def test_log_interaction_submit_creates_pending_card(db, notion):
    pid = await make_person(db)
    with patch_notion(notion):
        res = await writes.log_interaction(
            str(pid), "whatsapp", "Met at conference", request_id="req-log-1"
        )
    assert res["status"] == "pending"
    assert res["approval_token"].startswith("notion-page-")
    assert "approval required" in res["message"]
    row = await db.fetchrow("SELECT * FROM approvals WHERE request_id='req-log-1'")
    assert row["tool"] == "log_interaction"
    assert row["status"] == "pending"
    assert row["result"] == "pending"
    # No write yet
    assert await db.fetchval("SELECT count(*) FROM memories") == 0


async def test_log_interaction_approved_executes_and_audits(db, notion):
    pid = await make_person(db)
    with patch_notion(notion):
        res = await writes.log_interaction(
            str(pid), "whatsapp", "Met at conference", request_id="req-log-2"
        )
        notion.approve(res["approval_token"])
        final = await writes.finalize_approval("req-log-2")
    assert final["status"] == "approved"
    assert final["result"]["memory_id"]
    mem = await db.fetchrow("SELECT * FROM memories WHERE id=$1", final["result"]["memory_id"])
    assert mem["content"] == "Met at conference"
    assert mem["epistemic"] == "stated"
    audit = await db.fetchrow("SELECT * FROM approvals WHERE request_id='req-log-2'")
    assert audit["result"] == "success"
    assert audit["approved_by"] == "human-user-id"
    assert json.loads(audit["after_state"])["memory_id"] == final["result"]["memory_id"]
    assert json.loads(audit["before_state"])["person"]["display_name"] == "Ada"


async def test_log_interaction_rejected_no_write(db, notion):
    pid = await make_person(db)
    with patch_notion(notion):
        res = await writes.log_interaction(
            str(pid), "whatsapp", "Should not appear", request_id="req-log-3"
        )
        notion.reject(res["approval_token"])
        final = await writes.finalize_approval("req-log-3")
    assert final["status"] == "rejected"
    assert "no write performed" in final["message"]
    assert await db.fetchval("SELECT count(*) FROM memories") == 0
    audit = await db.fetchrow("SELECT * FROM approvals WHERE request_id='req-log-3'")
    assert audit["result"] == "rejected"


async def test_approval_without_human_approver_is_refused(db, notion):
    pid = await make_person(db)
    with patch_notion(notion):
        res = await writes.log_interaction(
            str(pid), "whatsapp", "No approver", request_id="req-log-4"
        )
        # Status approved but Approved By empty (agent-to-agent fake approval)
        notion.cards[res["approval_token"]]["status"] = "approved"
        final = await writes.finalize_approval("req-log-4")
    assert final["status"] == "error"
    assert "no human approver" in final["message"]
    assert await db.fetchval("SELECT count(*) FROM memories") == 0


async def test_log_interaction_idempotent_submit(db, notion):
    pid = await make_person(db)
    with patch_notion(notion):
        r1 = await writes.log_interaction(
            str(pid), "whatsapp", "Hello", request_id="req-log-idem"
        )
        r2 = await writes.log_interaction(
            str(pid), "whatsapp", "Hello", request_id="req-log-idem"
        )
    assert r1["approval_token"] == r2["approval_token"]
    assert len(notion.cards) == 1
    assert await db.fetchval("SELECT count(*) FROM approvals WHERE request_id='req-log-idem'") == 1


# --- resolve_commitment -----------------------------------------------------

async def test_resolve_commitment_flow(db, notion):
    pid = await make_person(db)
    cid = await db.fetchval(
        "INSERT INTO commitments (owner_person, what, direction) VALUES ($1,'deliver deck','we_owe') RETURNING id",
        pid,
    )
    with patch_notion(notion):
        res = await writes.resolve_commitment(str(cid), "done", request_id="req-res-1")
        notion.approve(res["approval_token"])
        final = await writes.finalize_approval("req-res-1")
    assert final["status"] == "approved"
    c = await db.fetchrow("SELECT * FROM commitments WHERE id=$1", cid)
    assert c["status"] == "done"
    assert c["resolved_at"] is not None


async def test_resolve_commitment_invalid_transition(db, notion):
    pid = await make_person(db)
    cid = await db.fetchval(
        "INSERT INTO commitments (owner_person, what, direction, status) VALUES ($1,'x','we_owe','done') RETURNING id",
        pid,
    )
    with patch_notion(notion), pytest.raises(ValueError, match="expected open"):
        await writes.resolve_commitment(str(cid), "done")


# --- merge_persons ----------------------------------------------------------

async def test_merge_persons_flow(db, notion):
    src = await make_person(db, "Duplicate Ada")
    tgt = await make_person(db, "Ada")
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'whatsapp','+123')", src
    )
    with patch_notion(notion):
        res = await writes.merge_persons(str(src), str(tgt), request_id="req-merge-1")
        notion.approve(res["approval_token"])
        final = await writes.finalize_approval("req-merge-1")
    assert final["status"] == "approved"
    s = await db.fetchrow("SELECT merged_into FROM persons WHERE id=$1", src)
    assert str(s["merged_into"]) == str(tgt)
    h = await db.fetchrow("SELECT person_id FROM handles WHERE handle='+123'")
    assert str(h["person_id"]) == str(tgt)


async def test_merge_self_rejected(db, notion):
    pid = await make_person(db)
    with patch_notion(notion), pytest.raises(ValueError, match="itself"):
        await writes.merge_persons(str(pid), str(pid))


# --- correct_memory ---------------------------------------------------------

async def test_correct_memory_supersedes_never_deletes(db, notion):
    pid = await make_person(db)
    mid = await db.fetchval(
        "INSERT INTO memories (person_id, content, epistemic) VALUES ($1,'wrong','stated') RETURNING id",
        pid,
    )
    with patch_notion(notion):
        res = await writes.correct_memory(str(mid), "corrected fact", request_id="req-corr-1")
        notion.approve(res["approval_token"])
        final = await writes.finalize_approval("req-corr-1")
    assert final["status"] == "approved"
    orig = await db.fetchrow("SELECT superseded_by FROM memories WHERE id=$1", mid)
    assert str(orig["superseded_by"]) == final["result"]["new_memory_id"]
    new = await db.fetchrow("SELECT * FROM memories WHERE id=$1", final["result"]["new_memory_id"])
    assert new["content"] == "corrected fact"
    assert new["superseded_by"] is None
    assert await db.fetchval("SELECT count(*) FROM memories") == 2


# --- validation -------------------------------------------------------------

async def test_log_interaction_empty_content_rejected(db, notion):
    pid = await make_person(db)
    with patch_notion(notion), pytest.raises(ValueError, match="non-empty"):
        await writes.log_interaction(str(pid), "whatsapp", "   ")


async def test_log_interaction_bad_epistemic_rejected(db, notion):
    pid = await make_person(db)
    with patch_notion(notion), pytest.raises(ValueError, match="verified or stated"):
        await writes.log_interaction(str(pid), "whatsapp", "x", epistemic="inferred")


# --- wait mode --------------------------------------------------------------

async def test_wait_mode_approves_when_card_flipped(db, notion):
    pid = await make_person(db)

    async def flip_soon(token, *a, **kw):
        notion.approve(token)
        return await FakeNotion.read_decision(notion, token)

    with patch_notion(notion):
        with patch.object(notion, "read_decision", side_effect=flip_soon):
            res = await writes.log_interaction(
                str(pid), "whatsapp", "wait flow", mode="wait",
                timeout_seconds=5, poll_interval=0.01, request_id="req-wait-1",
            )
    assert res["status"] == "approved"
    assert await db.fetchval("SELECT count(*) FROM memories") == 1
