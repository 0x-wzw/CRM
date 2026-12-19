"""Tests for approval-gated CIRM → vault promotion (v0.2.1)."""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from crm_mcp import writes
from test_contacts import CapturingNotion


@pytest.fixture
def notion():
    return CapturingNotion()


@pytest.fixture
def vault_root(tmp_path, monkeypatch):
    import crm_mcp.vault_export as ve
    monkeypatch.setattr(ve, "VAULT_ROOT", tmp_path)
    return tmp_path


async def _seed_person(db):
    pid = await db.fetchval(
        "INSERT INTO persons (display_name, org) VALUES ($1,$2) RETURNING id",
        "Ada Lovelace", "Analytical Engines",
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'email',$2)",
        pid, "ada@example.com",
    )
    await db.execute(
        """INSERT INTO memories (person_id, content, kind, epistemic, retention_class)
           VALUES ($1,$2,'relational','stated','persistent')""",
        pid, "Met Ada Lovelace at ada@example.com about +1 415 555 0100 project.",
    )
    return pid


async def test_build_note_redacts_pii_and_keeps_source_ids(db, vault_root):
    import crm_mcp.vault_export as ve

    pid = await _seed_person(db)
    note = await ve.build_note(db, str(pid), "2026-11-29")
    assert note["note_path"].startswith(ve.REPORT_PREFIX)
    assert note["counts"]["memories"] == 1
    assert "Ada Lovelace" not in note["content"]
    assert "ada@example.com" not in note["content"]
    assert "415 555 0100" not in note["content"]
    assert "[redacted]" in note["content"]
    assert "project" in note["content"]  # curated fact survives, not fully redacted
    assert "cirm://person/" in note["content"]
    assert note["source_ids"] and note["source_ids"][0] in note["content"]
    assert "type: report" in note["content"]
    assert "status: active" in note["content"]
    assert ve.AUTHORSHIP_TAG in note["content"]


async def test_variants_are_redacted(db, vault_root):
    import crm_mcp.vault_export as ve

    pid = await _seed_person(db)
    await db.execute(
        "INSERT INTO memories (person_id, content, kind, epistemic, retention_class) "
        "VALUES ($1,$2,'contextual','stated','persistent')",
        pid, "ada.lovelace and @ada_lovelace met on 4155550 with grace@example.com about launch.",
    )
    note = await ve.build_note(db, str(pid), "2026-11-30")
    low = note["content"].lower()
    for leaked in ("ada.lovelace", "@ada_lovelace", "4155550", "grace@example.com"):
        assert leaked not in low
    assert "launch" in low


async def test_export_submit_has_no_pii_and_writes_on_approval(db, notion, vault_root):
    pid = await _seed_person(db)
    with patch("crm_mcp.writes._notion", return_value=notion):
        res = await writes.export_to_vault(str(pid), request_id="req-vault-1")
    assert res["status"] == "pending"
    assert await db.fetchval("SELECT count(*) FROM vault_exports") == 0
    audit = await db.fetchrow("SELECT * FROM approvals WHERE request_id='req-vault-1'")
    payload = json.loads(audit["payload"])
    assert payload["person_id"] == str(pid)
    assert "Ada Lovelace" not in json.dumps(payload)
    assert "ada@example.com" not in json.dumps(payload)
    assert "Ada Lovelace" not in notion.prompts[res["approval_token"]]
    assert "ada@example.com" not in notion.prompts[res["approval_token"]]
    notion.approve(res["approval_token"])
    with patch("crm_mcp.writes._notion", return_value=notion):
        final = await writes.finalize_approval("req-vault-1")
    assert final["status"] == "approved"
    note_path = final["result"]["note_path"]
    target = vault_root / note_path
    assert target.exists()
    text = target.read_text()
    assert "Ada Lovelace" not in text
    assert "ada@example.com" not in text
    row = await db.fetchrow("SELECT * FROM vault_exports WHERE person_id=$1", pid)
    assert row["note_path"] == note_path
    assert row["approval_token"] == "req-vault-1"


async def test_export_rejected_writes_nothing(db, notion, vault_root):
    pid = await _seed_person(db)
    with patch("crm_mcp.writes._notion", return_value=notion):
        res = await writes.export_to_vault(str(pid), request_id="req-vault-reject")
        notion.reject(res["approval_token"])
        final = await writes.finalize_approval("req-vault-reject")
    assert final["status"] == "rejected"
    assert await db.fetchval("SELECT count(*) FROM vault_exports") == 0
    assert not list(vault_root.rglob("*.md"))


async def test_export_is_idempotent(db, notion, vault_root):
    pid = await _seed_person(db)
    with patch("crm_mcp.writes._notion", return_value=notion):
        res1 = await writes.export_to_vault(str(pid), request_id="req-vault-a")
        notion.approve(res1["approval_token"])
        await writes.finalize_approval("req-vault-a")
        res2 = await writes.export_to_vault(str(pid), request_id="req-vault-b")
        notion.approve(res2["approval_token"])
        final2 = await writes.finalize_approval("req-vault-b")
    assert final2["result"]["status"] == "already_exported"
    assert await db.fetchval("SELECT count(*) FROM vault_exports") == 1


async def test_stale_hash_is_refused(db, notion, vault_root):
    import crm_mcp.vault_export as ve

    pid = await _seed_person(db)
    with patch("crm_mcp.writes._notion", return_value=notion):
        res = await writes.export_to_vault(str(pid), request_id="req-vault-stale")
        # mutate the CIRM fact after approval but before finalize
        await db.execute(
            "INSERT INTO memories (person_id, content, kind, epistemic, retention_class) "
            "VALUES ($1,'New fact','relational','stated','persistent')", pid,
        )
        notion.approve(res["approval_token"])
        final = await writes.finalize_approval("req-vault-stale")
    assert final["status"] == "error"
    assert await db.fetchval("SELECT count(*) FROM vault_exports") == 0
    assert not list(vault_root.rglob("*.md"))


async def test_numeric_short_id_is_not_mistaken_for_a_phone(db, vault_root):
    """Regression: a UUID whose first 8 hex chars are digits must still export."""
    import crm_mcp.vault_export as ve

    pid = "08075331-be5d-4a07-bf1e-22ac9f8c5806"
    await db.execute(
        "INSERT INTO persons (id, display_name, org) VALUES ($1,'Ada Lovelace','Analytical Engines')",
        pid,
    )
    note = await ve.build_note(db, pid, "2026-11-30")
    assert "08075331" in note["note_path"]


def test_structural_exemption_does_not_hide_real_phones():
    import crm_mcp.vault_export as ve

    with pytest.raises(ValueError):
        ve._assert_no_pii("call 08075331 or +1 415 555 0100", [], structural=("08075331",))
