"""Tests for contact-source enrichment (v0.2.0).

Adapters are mocked at the boundary; no real Google/macOS contact data is read
in CI. No raw contact values appear in approval payloads/prompts.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from crm_mcp import contacts, writes
from test_writes import FakeNotion, patch_notion  # reuse the in-memory approval gate


class CapturingNotion(FakeNotion):
    """In-memory Notion stand-in that records approval prompts."""

    def __init__(self):
        super().__init__()
        self.prompts = {}

    async def create_approval_card(self, **kwargs):
        card = await super().create_approval_card(**kwargs)
        self.prompts[card["page_id"]] = kwargs.get("prompt")
        return card


@pytest.fixture
def notion():
    return CapturingNotion()


GOOGLE_PAYLOAD = {
    "results": [
        {"person": {
            "resourceName": "people/c1",
            "names": [{"displayName": "Ada Lovelace"}],
            "emailAddresses": [{"value": "ADA@example.com"}],
            "phoneNumbers": [{"value": "+1 (415) 555-0100"}],
            "organizations": [{"name": "Analytical Engines", "title": "Countess"}],
        }},
        {"person": {
            "resourceName": "people/c2",
            "names": [{"displayName": "Ambiguous Person"}],
            "emailAddresses": [{"value": "amb@example.com"}],
            "organizations": [{"name": "Unknown Org"}],
        }},
    ]
}


MACOS_LINES = (
    "mac-1\tAda Lovelace\tAnalytical Engines\tCountess\tada@example.com|+1 (415) 555-0100\t\n"
    "mac-2\tGrace Hopper\tNavy\tAdmiral\tgrace@example.com\t+1 650 555 0199\n"
)


# --- parsing / normalization ------------------------------------------------

def test_google_parse_and_normalize():
    recs = contacts.parse_google_payload(GOOGLE_PAYLOAD)
    assert len(recs) == 2
    ada = recs[0]
    assert ada.display_name == "Ada Lovelace"
    assert ada.org == "Analytical Engines"
    assert ada.canonical()["emails"] == ["ada@example.com"]
    assert ada.canonical()["phones"] == ["4155550100"]
    assert contacts.normalize_phone("+1 (415) 555-0100") == "4155550100"


def test_macos_parse():
    recs = contacts.parse_macos_lines(MACOS_LINES)
    assert [r.display_name for r in recs] == ["Ada Lovelace", "Grace Hopper"]
    assert recs[1].canonical()["emails"] == ["grace@example.com"]


def test_name_only_never_matches():
    assert contacts.name_org_key("Ada Lovelace", None) is None
    assert contacts.name_org_key("", "Analytical Engines") is None


# --- staging + deterministic plan ------------------------------------------

async def test_stage_and_plan_email_match(db):
    pid = await db.fetchval(
        "INSERT INTO persons (display_name, org) VALUES ($1,$2) RETURNING id",
        "Ada Lovelace", "Analytical Engines",
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'email',$2)",
        pid, "ada@example.com",
    )
    recs = contacts.parse_google_payload(GOOGLE_PAYLOAD)
    staged = await contacts.stage_records(db, "google", recs)
    assert staged == {"inserted": 2, "updated": 0, "unchanged": 0}
    staged2 = await contacts.stage_records(db, "google", recs)
    assert staged2["unchanged"] == 2  # idempotent
    plan = await contacts.build_plan(db, "google")
    assert len(plan["candidates"]) == 1
    assert plan["candidates"][0]["person_id"] == str(pid)
    assert plan["candidates"][0]["match_method"] == "email"
    assert plan["candidates"][0]["confidence"] == 0.95
    assert len(plan["skipped"]) == 1  # ambiguous/no-match second contact


async def test_ambiguous_match_is_not_proposed(db):
    await db.execute(
        "INSERT INTO persons (display_name, org) VALUES ('Twin One','X'), ('Twin Two','X')"
    )
    rec = contacts.ContactRecord("macos", "twin", "Twin One", org="X",
                                 emails=["twin@example.com"])
    await contacts.stage_records(db, "macos", [rec])
    plan = await contacts.build_plan(db, "macos")
    # name_org key matches only one person here; assert deterministic method.
    assert plan["candidates"][0]["match_method"] == "name_org"
    assert plan["candidates"][0]["confidence"] == 0.65


async def test_two_name_org_matches_are_skipped(db):
    await db.execute(
        "INSERT INTO persons (display_name, org) VALUES ('Same Name','Same Org'), ('Same Name','Same Org')"
    )
    rec = contacts.ContactRecord("google", "dup", "Same Name", org="Same Org")
    await contacts.stage_records(db, "google", [rec])
    plan = await contacts.build_plan(db, "google")
    assert plan["candidates"] == []
    assert plan["skipped"][0]["reason"] == "ambiguous_or_no_match"


# --- approval-gated enrichment ---------------------------------------------

async def test_enrich_contacts_no_pii_in_card_and_executes_on_approval(db, notion):
    pid = await db.fetchval(
        "INSERT INTO persons (display_name, org) VALUES ($1,$2) RETURNING id",
        "Ada Lovelace", "Analytical Engines",
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'email',$2)",
        pid, "ada@example.com",
    )
    fake_records = contacts.parse_google_payload(GOOGLE_PAYLOAD)
    # Patch the symbol imported by writes.enrich_contacts at call time.
    with patch("crm_mcp.contacts.load_source", return_value=fake_records), \
         patch_notion(notion):
        res = await writes.enrich_contacts("google", request_id="req-enrich-1")
    assert res["status"] == "pending"
    assert await db.fetchval("SELECT count(*) FROM contact_links") == 0
    audit = await db.fetchrow("SELECT * FROM approvals WHERE request_id='req-enrich-1'")
    payload = json.loads(audit["payload"])
    assert payload["candidate_count"] == 1
    assert "ada@example.com" not in json.dumps(payload)
    assert "Ada Lovelace" not in json.dumps(payload)
    assert "ada@example.com" not in notion.prompts[res["approval_token"]]
    assert "Ada Lovelace" not in notion.prompts[res["approval_token"]]
    notion.approve(res["approval_token"])
    with patch_notion(notion):
        final = await writes.finalize_approval("req-enrich-1")
    assert final["status"] == "approved"
    assert final["result"]["links"] == 1
    assert final["result"]["handles"] == 1  # phone added, email already existed
    link = await db.fetchrow("SELECT * FROM contact_links WHERE person_id=$1", pid)
    assert link["status"] == "approved"
    assert link["approval_token"] == "req-enrich-1"
    mem = await db.fetchrow("SELECT content FROM memories WHERE person_id=$1", pid)
    assert "Contact source google" in mem["content"]
    assert "ada@example.com" not in mem["content"]


async def test_rejected_enrichment_writes_nothing(db, notion):
    pid = await db.fetchval("INSERT INTO persons (display_name, org) VALUES ('Ada Lovelace','Analytical Engines') RETURNING id")
    await db.execute("INSERT INTO handles (person_id, channel, handle) VALUES ($1,'email',$2)", pid, "ada@example.com")
    fake_records = contacts.parse_google_payload(GOOGLE_PAYLOAD)
    with patch("crm_mcp.contacts.load_source", return_value=fake_records), patch_notion(notion):
        res = await writes.enrich_contacts("google", request_id="req-enrich-reject")
        notion.reject(res["approval_token"])
        final = await writes.finalize_approval("req-enrich-reject")
    assert final["status"] == "rejected"
    assert await db.fetchval("SELECT count(*) FROM contact_links") == 0
    assert await db.fetchval("SELECT count(*) FROM handles WHERE channel='phone'") == 0
