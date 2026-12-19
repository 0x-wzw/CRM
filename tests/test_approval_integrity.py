"""Security regressions for the approval boundary, ledger, and finalize path."""
from __future__ import annotations

import inspect
import json
from unittest.mock import patch

import pytest

from crm_mcp import writes
from crm_mcp.mcp_server import (
    correct_memory as mcp_correct,
    enrich_contacts as mcp_enrich,
    export_to_vault as mcp_export,
    log_interaction as mcp_log,
    merge_persons as mcp_merge,
    resolve_commitment as mcp_resolve,
)
from crm_mcp.notion import NotionClient
from crm_mcp.redact import assert_card_has_no_pii
from test_writes import FakeNotion, make_person, patch_notion


def _page(*, status, last_id, last_type, people_id, payload_text, request_id="req-1",
          created_by="bot", parent_db="db"):
    return {
        "url": "https://www.notion.so/req",
        "parent": {"database_id": parent_db},
        "created_by": {"id": created_by},
        "last_edited_by": {"id": last_id, "type": last_type},
        "properties": {
            "Status": {"select": {"name": status}},
            "Approved By": {"people": ([{"id": people_id}] if people_id else [])},
            "Approved At": {"date": {"start": "2026-12-12T00:00:00.000Z"}},
            "Request ID": {"rich_text": [{"plain_text": request_id}]},
            "Payload": {"rich_text": [{"plain_text": payload_text}]},
        },
    }


def test_interpret_page_rejects_bot_self_approval():
    text = "payload_hash=abc\nprecondition_hash=def\n{}"
    page = _page(status="approved", last_id="bot", last_type="bot", people_id="human",
                 payload_text=text)
    decision = NotionClient.interpret_page(page, bot_id="bot", db_id="db")
    assert decision["self_approved"] is True
    assert decision["approver_is_human"] is False
    assert decision["payload_hash"] == "abc"
    assert decision["precondition_hash"] == "def"


def test_interpret_page_accepts_human_editor_matching_approver():
    text = "payload_hash=abc\nprecondition_hash=def\n{}"
    page = _page(status="approved", last_id="human", last_type="person", people_id="human",
                 payload_text=text)
    decision = NotionClient.interpret_page(page, bot_id="bot", db_id="db")
    assert decision["self_approved"] is False
    assert decision["approver_is_human"] is True
    assert decision["approved_by"] == "human"
    assert decision["foreign_card"] is False


def test_interpret_page_flags_foreign_database():
    page = _page(status="approved", last_id="human", last_type="person", people_id="human",
                 payload_text="payload_hash=a\nprecondition_hash=b\n{}", parent_db="other")
    decision = NotionClient.interpret_page(page, bot_id="bot", db_id="db")
    assert decision["foreign_card"] is True


def test_card_guard_rejects_raw_content_field():
    with pytest.raises(ValueError, match="not allowed"):
        assert_card_has_no_pii(
            {"content": "hello there friend"},
            "Approve",
            {},
            identity=[],
            texts=["hello there friend"],
        )


@pytest.fixture
def notion():
    return FakeNotion()


async def test_legacy_card_has_no_pii_but_ledger_keeps_content(db, notion):
    pid = await db.fetchval(
        "INSERT INTO persons (display_name, org) VALUES ($1,$2) RETURNING id",
        "Ada Lovelace", "Analytical Engines",
    )
    content = "Email ada@example.com called +1 415 555 0199 about the deck."
    with patch_notion(notion):
        res = await writes.log_interaction(str(pid), "whatsapp", content, request_id="req-pii")
    token = res["approval_token"]
    blob = json.dumps({
        "prompt": notion.prompts[token],
        "payload": notion.payloads[token],
        "before": notion.befores[token],
    })
    for secret in ("Ada Lovelace", "Analytical Engines", "ada@example.com", "415 555 0199", "about the deck"):
        assert secret not in blob
    assert "content_sha256" in blob
    stored = json.loads((await db.fetchrow(
        "SELECT payload FROM approvals WHERE request_id='req-pii'"
    ))["payload"])
    assert stored["content"] == content
    assert res["request_id"] == "req-pii"
    notion.approve(token)
    with patch_notion(notion):
        final = await writes.finalize_approval("req-pii")
    assert final["status"] == "approved"
    assert await db.fetchval("SELECT content FROM memories") == content


async def test_resolve_merge_and_correct_cards_omit_raw_text(db, notion):
    pid = await make_person(db, "Ada Lovelace")
    other = await make_person(db, "Grace Hopper")
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'email','ada@example.com')",
        pid,
    )
    cid = await db.fetchval(
        "INSERT INTO commitments (owner_person, what, direction) VALUES ($1,$2,'we_owe') RETURNING id",
        pid, "Send the private deck to ada@example.com",
    )
    mid = await db.fetchval(
        "INSERT INTO memories (person_id, content, epistemic) VALUES ($1,$2,'stated') RETURNING id",
        pid, "Original secret fact about Ada Lovelace",
    )
    with patch_notion(notion):
        resolved = await writes.resolve_commitment(
            str(cid), "done", "call +1 415 555 0199", request_id="req-r"
        )
        merged = await writes.merge_persons(str(pid), str(other), request_id="req-m")
        corrected = await writes.correct_memory(
            str(mid), "Corrected fact with grace@example.com", request_id="req-c"
        )
    for res, banned in (
        (resolved, ["Send the private deck", "ada@example.com", "415 555 0199"]),
        (merged, ["Ada Lovelace", "Grace Hopper", "ada@example.com"]),
        (corrected, ["Original secret fact", "grace@example.com", "Corrected fact"]),
    ):
        blob = json.dumps({
            "prompt": notion.prompts[res["approval_token"]],
            "payload": notion.payloads[res["approval_token"]],
            "before": notion.befores[res["approval_token"]],
        })
        for secret in banned:
            assert secret not in blob, secret


async def test_integration_cannot_self_approve(db, notion):
    pid = await make_person(db, "Ada Lovelace")
    with patch_notion(notion):
        res = await writes.log_interaction(
            str(pid), "whatsapp", "A private note for the ledger only.", request_id="req-forge"
        )
        notion.forge_approval(res["approval_token"])
        final = await writes.finalize_approval("req-forge")
    assert final["status"] == "error"
    assert "self-approve" in final["message"]
    assert await db.fetchval("SELECT count(*) FROM memories") == 0
    audit = await db.fetchrow("SELECT status, error_message FROM approvals WHERE request_id='req-forge'")
    assert audit["status"] == "error"


async def test_tampered_card_hash_is_refused(db, notion):
    pid = await make_person(db, "Ada Lovelace")
    with patch_notion(notion):
        res = await writes.log_interaction(
            str(pid), "whatsapp", "A private note for the ledger only.", request_id="req-tamper"
        )
        notion.cards[res["approval_token"]]["payload_hash"] = "f" * 64
        notion.approve(res["approval_token"])
        final = await writes.finalize_approval("req-tamper")
    assert final["status"] == "error"
    assert "payload hash" in final["message"]
    assert await db.fetchval("SELECT count(*) FROM memories") == 0


async def test_approver_must_match_editor(db, notion):
    pid = await make_person(db, "Ada Lovelace")
    with patch_notion(notion):
        res = await writes.log_interaction(
            str(pid), "whatsapp", "A private note for the ledger only.", request_id="req-mismatch"
        )
        notion.approve(res["approval_token"], by="alice-user")
        notion.cards[res["approval_token"]]["last_edited_by"] = "bob-user"
        final = await writes.finalize_approval("req-mismatch")
    assert final["status"] == "error"
    assert "does not match" in final["message"]
    assert await db.fetchval("SELECT count(*) FROM memories") == 0


async def test_finalize_rechecks_drift_for_each_legacy_tool(db, notion):
    person = await make_person(db, "Ada Lovelace")
    other = await make_person(db, "Grace Hopper")
    cid = await db.fetchval(
        "INSERT INTO commitments (owner_person, what, direction) VALUES ($1,'deliver','we_owe') RETURNING id",
        person,
    )
    mid = await db.fetchval(
        "INSERT INTO memories (person_id, content, epistemic) VALUES ($1,'old fact','stated') RETURNING id",
        person,
    )
    with patch_notion(notion):
        log_res = await writes.log_interaction(
            str(person), "whatsapp", "A private note for the ledger only.", request_id="drift-log"
        )
        res_res = await writes.resolve_commitment(str(cid), "done", request_id="drift-res")
        merge_res = await writes.merge_persons(str(person), str(other), request_id="drift-merge")
        corr_res = await writes.correct_memory(str(mid), "new fact", request_id="drift-corr")
        # State drifts after submit.
        sink = await make_person(db, "Sink")
        await db.execute("UPDATE persons SET merged_into=$2 WHERE id=$1", person, sink)
        await db.execute("UPDATE commitments SET status='cancelled' WHERE id=$1", cid)
        await db.execute(
            "UPDATE memories SET superseded_by=$1 WHERE id=$1", mid
        )
        for token in (log_res, res_res, merge_res, corr_res):
            notion.approve(token["approval_token"])
        log_final = await writes.finalize_approval("drift-log")
        res_final = await writes.finalize_approval("drift-res")
        merge_final = await writes.finalize_approval("drift-merge")
        corr_final = await writes.finalize_approval("drift-corr")
    assert log_final["status"] == "error"
    assert res_final["status"] == "error"
    assert merge_final["status"] == "error"
    assert corr_final["status"] == "error"
    assert await db.fetchval("SELECT count(*) FROM memories WHERE content='A private note for the ledger only.'") == 0
    assert await db.fetchval("SELECT count(*) FROM memories WHERE content='new fact'") == 0
    assert await db.fetchval("SELECT status FROM commitments WHERE id=$1", cid) == "cancelled"
    for req in ("drift-log", "drift-res", "drift-merge", "drift-corr"):
        status = await db.fetchval("SELECT status FROM approvals WHERE request_id=$1", req)
        assert status == "error"


async def test_enrich_finalize_refuses_stale_plan(db, notion):
    from crm_mcp import contacts
    pid = await db.fetchval(
        "INSERT INTO persons (display_name, org) VALUES ('Ada Lovelace','Analytical Engines') RETURNING id"
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'email','ada@example.com')",
        pid,
    )
    records = contacts.parse_google_payload({
        "results": [{"person": {
            "resourceName": "people/c1",
            "names": [{"displayName": "Ada Lovelace"}],
            "emailAddresses": [{"value": "ada@example.com"}],
        }}]
    })
    with patch_notion(notion), \
         __import__("unittest").mock.patch("crm_mcp.contacts.load_source", return_value=records):
        res = await writes.enrich_contacts("google", request_id="req-stale-enrich")
        await db.execute("DELETE FROM contact_sources")
        notion.approve(res["approval_token"])
        final = await writes.finalize_approval("req-stale-enrich")
    assert final["status"] == "error"
    assert "stale" in final["message"]
    assert await db.fetchval("SELECT count(*) FROM contact_links") == 0
    audit = await db.fetchrow("SELECT status FROM approvals WHERE request_id='req-stale-enrich'")
    assert audit["status"] == "error"


async def test_ledger_rejects_forged_and_rewritten_rows(db):
    with pytest.raises(Exception, match="pending"):
        await db.execute(
            """INSERT INTO approvals
               (tool, agent, approval_token, payload, result, status, request_id,
                payload_hash, precondition_hash)
               VALUES ('log_interaction','t','tok','{}'::jsonb,'success','approved',
                       'forged','h','p')"""
        )
    await db.execute(
        """INSERT INTO approvals
           (tool, agent, approval_token, payload, result, status, request_id,
            payload_hash, precondition_hash)
           VALUES ('log_interaction','t','tok','{}'::jsonb,'pending','pending',
                   'ledger-1','hash-1','pre-1')"""
    )
    with pytest.raises(Exception, match="immutable"):
        await db.execute(
            "UPDATE approvals SET payload='{\"forged\":true}'::jsonb WHERE request_id='ledger-1'"
        )
    with pytest.raises(Exception, match="immutable"):
        await db.execute(
            "UPDATE approvals SET payload_hash='changed' WHERE request_id='ledger-1'"
        )
    with pytest.raises(Exception, match="append-only"):
        await db.execute("DELETE FROM approvals WHERE request_id='ledger-1'")
    await db.execute(
        """UPDATE approvals
           SET status='approved', result='success', approved_by='human', updated_at=now()
           WHERE request_id='ledger-1'"""
    )
    with pytest.raises(Exception, match="terminal"):
        await db.execute(
            "UPDATE approvals SET error_message='rewrite' WHERE request_id='ledger-1'"
        )


async def test_limited_role_cannot_delete_or_rewrite_payload(db):
    is_super = await db.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
    if not is_super:
        pytest.skip("role simulation needs a superuser connection")
    await db.execute("DROP ROLE IF EXISTS cirm_limited")
    await db.execute("CREATE ROLE cirm_limited NOINHERIT")
    await db.execute("GRANT SELECT, INSERT, DELETE ON approvals TO cirm_limited")
    await db.execute(
        """GRANT UPDATE (status, result, after_state, approved_by, error_message, updated_at)
           ON approvals TO cirm_limited"""
    )
    await db.execute("GRANT USAGE, SELECT ON SEQUENCE approvals_id_seq TO cirm_limited")
    try:
        await db.execute(
            """INSERT INTO approvals
               (tool, agent, approval_token, payload, result, status, request_id,
                payload_hash, precondition_hash)
               VALUES ('log_interaction','t','tok','{}'::jsonb,'pending','pending',
                       'limited-1','hash-1','pre-1')"""
        )
        await db.execute("SET ROLE cirm_limited")
        with pytest.raises(Exception, match="append-only"):
            await db.execute("DELETE FROM approvals WHERE request_id='limited-1'")
        with pytest.raises(Exception, match="permission denied"):
            await db.execute(
                "UPDATE approvals SET payload='{\"x\":1}'::jsonb WHERE request_id='limited-1'"
            )
        await db.execute(
            """UPDATE approvals SET status='error', result='error', error_message='stopped', updated_at=now()
               WHERE request_id='limited-1'"""
        )
    finally:
        await db.execute("RESET ROLE")
        await db.execute("REVOKE ALL ON TABLE approvals FROM cirm_limited")
        await db.execute("REVOKE ALL ON SEQUENCE approvals_id_seq FROM cirm_limited")
        await db.execute("DROP ROLE cirm_limited")
    status = await db.fetchval("SELECT status FROM approvals WHERE request_id='limited-1'")
    assert status == "error"


async def test_mismatched_request_id_replay_does_not_authorize_a_different_write(db, notion):
    """mode=wait on a reused request_id must not execute the new arguments."""
    pid = await make_person(db, "Ada Lovelace")
    original = "A private note for the ledger only."
    swapped = "A different private note that was not approved."
    with patch_notion(notion):
        first = await writes.log_interaction(
            str(pid), "whatsapp", original, request_id="req-replay"
        )
        assert first["status"] == "pending"

        async def approve_on_read(page_id):
            notion.approve(page_id)
            return await FakeNotion.read_decision(notion, page_id)

        with patch.object(notion, "read_decision", side_effect=approve_on_read):
            replay = await writes.log_interaction(
                str(pid), "whatsapp", swapped, request_id="req-replay",
                mode="wait", timeout_seconds=2, poll_interval=0.01,
            )
    assert replay["status"] == "error"
    assert "does not match" in replay["message"]
    assert await db.fetchval("SELECT count(*) FROM memories") == 0
    row = await db.fetchrow("SELECT status, payload FROM approvals WHERE request_id='req-replay'")
    assert row["status"] == "pending"
    assert json.loads(row["payload"])["content"] == original
    notion.approve(first["approval_token"])
    with patch_notion(notion):
        final = await writes.finalize_approval("req-replay")
    assert final["status"] == "approved"
    assert await db.fetchval("SELECT content FROM memories") == original


def test_write_tools_expose_request_id():
    for fn in (mcp_log, mcp_resolve, mcp_merge, mcp_correct, mcp_enrich, mcp_export):
        assert "request_id" in inspect.signature(fn).parameters


async def test_mcp_log_interaction_forwards_request_id(db, notion):
    pid = await make_person(db, "Ada Lovelace")
    with patch_notion(notion):
        res = await mcp_log(
            str(pid), "whatsapp", "A private note for the ledger only.",
            request_id="mcp-req-1",
        )
    assert res["request_id"] == "mcp-req-1"
    assert res["status"] == "pending"
    again = None
    with patch_notion(notion):
        again = await mcp_log(
            str(pid), "whatsapp", "A private note for the ledger only.",
            request_id="mcp-req-1",
        )
    assert again["approval_token"] == res["approval_token"]
    assert "idempotent" in again["message"]


def test_card_check_allows_numeric_note_short_id_but_not_phones():
    from crm_mcp.redact import assert_card_has_no_pii

    path = "Knowledge/20-Reports/2026-12-13-CIRM-Person-08075331.md"
    assert_card_has_no_pii({"note_path": path}, f"Approve export to {path}", None)
    with pytest.raises(ValueError, match="email or phone"):
        assert_card_has_no_pii({"note_path": path}, "call +1 415 555 0100", None)
