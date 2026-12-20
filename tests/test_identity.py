"""Cross-platform identity resolution tests: normalisation, ID card, resolution."""
from __future__ import annotations

import pytest

from crm_mcp.identity import (
    infer_shared_contact_identities,
    jid_phone,
    normalize_email,
    normalize_handle_value,
    normalize_phone,
    resolve_identity,
    value_hash,
)
from crm_mcp.links import list_candidates


def test_normalisation_across_platform_encodings():
    # The same phone, encoded three ways, collapses to one key.
    assert jid_phone("60122842839@s.whatsapp.net") == "60122842839"[-10:]
    assert normalize_phone("+60 12-345 6789") == normalize_phone("60123456789")
    assert normalize_email("Ada.Lovelace@ACME.io") == "ada.lovelace@acme.io"
    assert normalize_handle_value("whatsapp", "60122842839@s.whatsapp.net")["phone"].endswith("42839")
    assert normalize_handle_value("email", "ada@acme.io") == {"email": "ada@acme.io"}
    assert normalize_handle_value("telegram", "@ada_l") == {}  # no contact key
    assert normalize_phone("abc") is None
    assert normalize_email("not-an-email") is None


def test_value_hash_is_stable_and_non_reversible():
    assert value_hash("ada@acme.io") == value_hash("ada@acme.io")
    assert value_hash("ada@acme.io") != value_hash("bob@acme.io")
    assert "ada" not in value_hash("ada@acme.io")


async def _seed_two_persons_same_phone(db):
    a = await db.fetchval("INSERT INTO persons (display_name) VALUES ('Ada Lovelace') RETURNING id")
    b = await db.fetchval("INSERT INTO persons (display_name) VALUES ('Ada L.') RETURNING id")
    # The same phone, two encodings, two platforms.
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'whatsapp','60123456789@s.whatsapp.net')",
        a,
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'email','ada@acme.io')",
        a,
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'telegram','+60123456789')",
        b,
    )
    return str(a), str(b)


async def test_shared_contact_key_proposes_merge_candidate(db):
    a, b = await _seed_two_persons_same_phone(db)
    proposed = await infer_shared_contact_identities(db)
    assert proposed >= 1
    rows = await list_candidates(db)
    merges = [r for r in rows if r["rel"] == "merge_person"
              and {r["src_id"], r["dst_id"]} == {a, b}]
    assert merges, rows
    evidence = merges[0]["evidence"] if isinstance(merges[0]["evidence"], dict) else __import__("json").loads(merges[0]["evidence"])
    assert evidence["signal"] == "shared_contact_value"
    assert evidence["value_type"] == "phone"
    assert sorted(evidence["channels"]) == ["telegram", "whatsapp"]


async def test_single_owner_proposes_nothing(db):
    await db.fetchval("INSERT INTO persons (display_name) VALUES ('Solo Person')")
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ((SELECT id FROM persons LIMIT 1),'email','solo@x.io')"
    )
    assert await infer_shared_contact_identities(db) == 0
    assert await list_candidates(db) == []


async def test_resolve_identity_by_email_handle(db):
    a, _b = await _seed_two_persons_same_phone(db)
    result = await resolve_identity(db, "ada@acme.io")
    assert result["resolved"] is True
    assert result["person_id"] == a
    assert result["matched_by"] == "handle"
    assert set(result["handles_by_platform"]) == {"whatsapp", "email"}


async def test_resolve_identity_by_phone_encoding(db):
    _a, b = await _seed_two_persons_same_phone(db)
    # The telegram handle is a phone with formatting; query by the exact handle.
    result = await resolve_identity(db, "+60123456789")
    assert result["resolved"] is True
    assert result["person_id"] == b
    assert result["matched_by"] == "handle"


async def test_resolve_identity_ambiguous_phone_returns_pending_merge(db):
    _a, _b = await _seed_two_persons_same_phone(db)
    await infer_shared_contact_identities(db)
    # The same phone key owns BOTH person rows: ambiguous until merged.
    result = await resolve_identity(db, "+60 1234 56789")
    assert result["resolved"] is False
    assert result["ambiguous"] is True
    assert len(result["person_ids"]) == 2
    assert result["pending_merge_candidate_id"] is not None


async def test_resolve_identity_by_display_name(db):
    a, _b = await _seed_two_persons_same_phone(db)
    result = await resolve_identity(db, "Ada Lovelace")
    assert result["resolved"] is True
    assert result["person_id"] == a
    assert result["matched_by"] == "display_name"


async def test_resolve_identity_includes_corroboration_and_candidates(db):
    a, b = await _seed_two_persons_same_phone(db)
    await infer_shared_contact_identities(db)
    # A conversation on telegram mentions Ada's email: cross-platform corroboration.
    await db.execute(
        """INSERT INTO raw_messages (channel, thread_id, direction, sender_handle, content, ts, message_key)
           VALUES ('telegram','t','in','+60123456789','reach me at ada@acme.io anytime', now(), 'm1')"""
    )
    result = await resolve_identity(db, "Ada Lovelace")
    assert result["resolved"] is True
    types = {c["value_type"] for c in result["corroboration"]}
    assert "email" in types
    assert result["open_identity_candidates"], "merge candidate should surface in the ID card"
    # Raw contact values never leak into corroboration output.
    assert all("value_hash" in c and "ada@acme.io" not in str(c) for c in result["corroboration"])


async def test_resolve_identity_unmatched_returns_hint(db):
    result = await resolve_identity(db, "nobody-here-xyz")
    assert result["resolved"] is False
    assert "hint" in result


async def test_resolve_identity_requires_query(db):
    with pytest.raises(ValueError):
        await resolve_identity(db, "   ")
