"""Knowledge graph: typed nodes, approval-gated edges, append-only corrections."""
from __future__ import annotations

import json

import pytest

from crm_mcp import graph, writes
from crm_mcp.mcp_server import graph_neighborhood
from test_writes import FakeNotion, make_person, patch_notion


@pytest.fixture
def notion():
    return FakeNotion()


async def _approve_register(db, notion, entity_type, name, request_id, organization_id=""):
    with patch_notion(notion):
        res = await writes.register_entity(
            entity_type, name, organization_id=organization_id, request_id=request_id
        )
        token = res["approval_token"]
        blob = json.dumps({
            "prompt": notion.prompts[token],
            "payload": notion.payloads[token],
            "before": notion.befores[token],
        })
        assert name not in blob
        notion.approve(token)
        final = await writes.finalize_approval(request_id)
    assert final["status"] == "approved"
    return final["result"]["entity_id"]


async def test_register_org_redacts_name_and_creates_node(db, notion):
    org_id = await _approve_register(db, notion, "org", "Analytical Engines", "req-org-1")
    name = await db.fetchval("SELECT name FROM organizations WHERE id=$1", org_id)
    assert name == "Analytical Engines"


async def test_assert_edge_and_neighborhood(db, notion):
    pid = await make_person(db, "Ada Lovelace")
    org_id = await _approve_register(db, notion, "org", "Analytical Engines", "req-org-2")
    with patch_notion(notion):
        res = await writes.assert_edge(
            "person", str(pid), "org", org_id, "works_at", request_id="req-edge-1"
        )
        blob = json.dumps({
            "prompt": notion.prompts[res["approval_token"]],
            "payload": notion.payloads[res["approval_token"]],
        })
        assert "Ada Lovelace" not in blob
        assert "Analytical Engines" not in blob
        notion.approve(res["approval_token"])
        final = await writes.finalize_approval("req-edge-1")
    assert final["status"] == "approved"
    hops = await graph_neighborhood("person", str(pid))
    assert len(hops) == 1
    assert hops[0]["rel"] == "works_at"
    assert hops[0]["name"] == "Analytical Engines"
    assert hops[0]["epistemic"] == "stated"


async def test_duplicate_active_edge_is_refused(db, notion):
    pid = await make_person(db, "Ada Lovelace")
    org_id = await _approve_register(db, notion, "org", "Analytical Engines", "req-org-3")
    with patch_notion(notion):
        res = await writes.assert_edge(
            "person", str(pid), "org", org_id, "works_at", request_id="req-edge-dup-a"
        )
        notion.approve(res["approval_token"])
        await writes.finalize_approval("req-edge-dup-a")
        with pytest.raises(ValueError, match="already exists"):
            await writes.assert_edge(
                "person", str(pid), "org", org_id, "works_at", request_id="req-edge-dup-b"
            )


async def test_supersede_keeps_the_old_edge(db, notion):
    pid = await make_person(db, "Ada Lovelace")
    org_id = await _approve_register(db, notion, "org", "Analytical Engines", "req-org-4")
    with patch_notion(notion):
        res = await writes.assert_edge(
            "person", str(pid), "org", org_id, "works_at",
            epistemic="inferred", request_id="req-edge-old",
        )
        notion.approve(res["approval_token"])
        old = await writes.finalize_approval("req-edge-old")
        old_id = old["result"]["edge_id"]
        res2 = await writes.assert_edge(
            "person", str(pid), "org", org_id, "works_at",
            epistemic="verified", supersedes_edge_id=old_id, request_id="req-edge-new",
        )
        notion.approve(res2["approval_token"])
        new = await writes.finalize_approval("req-edge-new")
    assert new["status"] == "approved"
    old_row = await db.fetchrow("SELECT superseded_by, epistemic FROM edges WHERE id=$1", old_id)
    assert old_row["superseded_by"] == new["result"]["edge_id"]
    assert old_row["epistemic"] == "inferred"
    assert await db.fetchval("SELECT count(*) FROM edges") == 2
    hops = await graph.neighborhood(db, "org", org_id)
    assert len(hops) == 1
    assert hops[0]["epistemic"] == "verified"


async def test_invalid_relation_rejected_before_card(db, notion):
    a = await make_person(db, "Ada Lovelace")
    b = await make_person(db, "Grace Hopper")
    with patch_notion(notion), pytest.raises(ValueError, match="not allowed"):
        await writes.assert_edge("person", str(a), "person", str(b), "works_at")
    assert notion.cards == {}


async def test_edge_delete_is_forbidden(db):
    pid = await make_person(db, "Ada Lovelace")
    org_id = await db.fetchval(
        "INSERT INTO organizations (name) VALUES ('Analytical Engines') RETURNING id"
    )
    edge_id = await db.fetchval(
        """INSERT INTO edges (src_type, src_id, dst_type, dst_id, rel)
           VALUES ('person', $1, 'org', $2, 'works_at') RETURNING id""",
        pid, org_id,
    )
    with pytest.raises(Exception, match="append-only"):
        await db.execute("DELETE FROM edges WHERE id=$1", edge_id)
    with pytest.raises(Exception, match="not deleted"):
        await db.execute("DELETE FROM organizations WHERE id=$1", org_id)


async def test_dangling_destination_is_rejected(db):
    pid = await make_person(db, "Ada Lovelace")
    with pytest.raises(Exception, match="does not exist"):
        await db.execute(
            """INSERT INTO edges (src_type, src_id, dst_type, dst_id, rel)
               VALUES ('person', $1, 'org', '55555555-5555-5555-5555-555555555555', 'works_at')""",
            pid,
        )
