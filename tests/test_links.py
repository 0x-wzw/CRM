"""Hidden-link inference tests: candidates, evidence, reconciliation, vault links."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from crm_mcp.context import build_context
from crm_mcp.links import infer_hidden_links, list_candidates, reconcile_candidates
from crm_mcp.semantic import store_embedding, embed_text


async def _seed_pair(db, *, name_a="Ada Lovelace", name_b="Bob Reyes",
                     channels_a=("telegram",), channels_b=("whatsapp",)):
    a = await db.fetchval("INSERT INTO persons (display_name) VALUES ($1) RETURNING id", name_a)
    b = await db.fetchval("INSERT INTO persons (display_name) VALUES ($1) RETURNING id", name_b)
    for ch in channels_a:
        await db.execute("INSERT INTO handles (person_id, channel, handle) VALUES ($1,$2,$3)",
                         a, ch, f"@a-{ch}")
    for ch in channels_b:
        await db.execute("INSERT INTO handles (person_id, channel, handle) VALUES ($1,$2,$3)",
                         b, ch, f"@b-{ch}")
    return str(a), str(b)


async def _seed_shared_episode(db, a, b, content="Kickoff on the Aurora rollout."):
    msg = await db.fetchval(
        """INSERT INTO raw_messages (channel, thread_id, direction, sender_handle,
                                     content, ts, message_key)
           VALUES ('telegram','t','in','@a-telegram',$1, now() - interval '30 hours', $2)
           RETURNING id""",
        content, f"k-{content[:12]}-{await db.fetchval('SELECT COUNT(*) FROM raw_messages')}",
    )
    return await db.fetchval(
        """INSERT INTO episodes (participant_ids, topic, summary, source_message_ids)
           VALUES ($1::uuid[], 'rollout', 'planning', $2) RETURNING id""",
        [str(a), str(b)], [msg],
    )


async def _seed_org_mentions(db, org_name, a, contents):
    org = await db.fetchval("INSERT INTO organizations (name) VALUES ($1) RETURNING id", org_name)
    for i, content in enumerate(contents):
        msg = await db.fetchval(
            """INSERT INTO raw_messages (channel, thread_id, direction, sender_handle,
                                         content, ts, message_key)
               VALUES ('email','t','in','@a-telegram',$1, now() - interval '30 hours', $2)
               RETURNING id""",
            content, f"o-{i}-{org_name[:8]}",
        )
        await db.fetchval(
            """INSERT INTO episodes (participant_ids, topic, source_message_ids)
               VALUES ($1::uuid[], 'ops', $2) RETURNING id""",
            [str(a)], [msg],
        )
    return str(org)


async def test_knows_candidate_from_co_participation(db):
    a, b = await _seed_pair(db)
    for _ in range(2):
        await _seed_shared_episode(db, a, b)
    result = await infer_hidden_links(db)
    assert result["candidates_proposed"] >= 1

    rows = await list_candidates(db)
    knows = [r for r in rows if r["rel"] == "knows" and {r["src_id"], r["dst_id"]} == {a, b}]
    assert knows, rows
    cand = knows[0]
    assert cand["status"] == "open"
    assert cand["score"] >= 0.55
    evidence = cand["evidence"] if isinstance(cand["evidence"], dict) else json.loads(cand["evidence"])
    assert evidence["signal"] == "co_participation"
    assert len(evidence["episode_ids"]) == 2

    # Existing active edge suppresses a duplicate proposal.
    await db.execute(
        """INSERT INTO edges (src_type, src_id, dst_type, dst_id, rel, epistemic)
           VALUES ('person', $1::uuid, 'person', $2::uuid, 'knows', 'stated')""",
        a, b,
    )
    await db.execute("UPDATE link_candidates SET status='dismissed'")  # decisions are kept
    await infer_hidden_links(db)
    rows = await list_candidates(db)
    assert not [r for r in rows if r["rel"] == "knows" and {r["src_id"], r["dst_id"]} == {a, b}]


async def test_works_at_candidate_from_co_mention(db):
    a, _b = await _seed_pair(db)
    await _seed_org_mentions(db, "Acme Labs", a, [
        "Acme Labs signed the agreement.",
        "Acme Labs scheduled onboarding.",
    ])
    await build_context(db)
    await infer_hidden_links(db)
    rows = await list_candidates(db)
    works = [r for r in rows if r["rel"] == "works_at" and r["src_id"] == a]
    assert works
    assert works[0]["dst_type"] == "org"
    evidence = works[0]["evidence"] if isinstance(works[0]["evidence"], dict) else json.loads(works[0]["evidence"])
    assert evidence["shared_episodes"] == 2


async def test_merge_person_identity_candidate_on_disjoint_platforms(db):
    a, b = await _seed_pair(db, name_a="Ada Lovelace", name_b="Ada  Lovelace",
                            channels_a=("telegram",), channels_b=("whatsapp",))
    await infer_hidden_links(db)
    rows = await list_candidates(db)
    merges = [r for r in rows if r["rel"] == "merge_person"]
    assert merges
    assert {merges[0]["src_id"], merges[0]["dst_id"]} == {a, b}
    evidence = merges[0]["evidence"] if isinstance(merges[0]["evidence"], dict) else json.loads(merges[0]["evidence"])
    assert evidence["signal"] == "identity"


async def test_merge_person_skipped_when_same_platform(db):
    # Same normalized name but both present on telegram: distinct people.
    await _seed_pair(db, name_a="Grace Hopper", name_b="Grace  Hopper",
                     channels_a=("telegram",), channels_b=("telegram",))
    await infer_hidden_links(db)
    rows = await list_candidates(db)
    assert not [r for r in rows if r["rel"] == "merge_person"]


async def test_cotopic_candidate_without_shared_episodes(db):
    a, b = await _seed_pair(db)
    # Same topic vocabulary, no shared episode: co-topic signal only.
    await store_embedding(db, "persons", "id", a, embed_text(
        "Aurora rollout planning for Acme Labs onboarding"))
    await store_embedding(db, "persons", "id", b, embed_text(
        "Aurora rollout planning for Acme Labs onboarding"))
    await infer_hidden_links(db)
    rows = await list_candidates(db)
    cotopic = [r for r in rows if r["rel"] == "knows"
               and {r["src_id"], r["dst_id"]} == {a, b}
               and (r["evidence"] if isinstance(r["evidence"], dict) else json.loads(r["evidence"]))["signal"] == "co_topic"]
    assert cotopic
    assert cotopic[0]["score"] == pytest.approx(0.5)


async def test_reconcile_marks_accepted_and_dismissed(db):
    a, b = await _seed_pair(db)
    await _seed_shared_episode(db, a, b)
    await _seed_shared_episode(db, a, b)
    await infer_hidden_links(db)
    cand = (await list_candidates(db))[0]

    # Approve the request: candidate becomes accepted with the edge id.
    await db.execute(
        """UPDATE link_candidates SET status='submitted', request_id='req-1' WHERE id=$1""",
        cand["id"],
    )
    await db.execute(
        """INSERT INTO approvals (tool, agent, approval_token, payload, request_id,
                                  status, payload_hash, precondition_hash)
           VALUES ('assert_edge','agent-x','tok','{}','req-1','pending','ph','pch')"""
    )
    await db.execute(
        """UPDATE approvals SET status='approved', result='success', approved_by='human-reviewer'
           WHERE request_id='req-1'"""
    )
    result = await reconcile_candidates(db)
    assert result["accepted"] == 1
    row = await db.fetchrow("SELECT status FROM link_candidates WHERE id=$1", cand["id"])
    assert row["status"] == "accepted"

    # A rejected request dismisses its candidate.
    cand2 = (await list_candidates(db, status="open"))
    if cand2:
        c = cand2[0]
        await db.execute(
            "UPDATE link_candidates SET status='submitted', request_id='req-2' WHERE id=$1", c["id"],
        )
        await db.execute(
            """INSERT INTO approvals (tool, agent, approval_token, payload, request_id,
                                      status, payload_hash, precondition_hash)
               VALUES ('assert_edge','agent-x','tok2','{}','req-2','pending','ph','pch')"""
        )
        await db.execute(
            """UPDATE approvals SET status='rejected', result='rejected'
               WHERE request_id='req-2'"""
        )
        result = await reconcile_candidates(db)
        assert result["dismissed"] >= 1


async def test_decided_candidates_are_never_rewritten(db):
    a, b = await _seed_pair(db)
    await _seed_shared_episode(db, a, b)
    await infer_hidden_links(db)
    cand = (await list_candidates(db))[0]
    await db.execute(
        "UPDATE link_candidates SET status='dismissed', score=0.1 WHERE id=$1", cand["id"],
    )
    await infer_hidden_links(db)
    row = await db.fetchrow("SELECT status, score FROM link_candidates WHERE id=$1", cand["id"])
    assert row["status"] == "dismissed"
    assert row["score"] == pytest.approx(0.1)  # a decision is never overwritten


async def test_candidates_are_never_deleted(db):
    a, b = await _seed_pair(db)
    await _seed_shared_episode(db, a, b)
    await infer_hidden_links(db)
    cand = (await list_candidates(db))[0]
    with pytest.raises(Exception):
        await db.execute("DELETE FROM link_candidates WHERE id=$1", cand["id"])


async def test_vault_note_hidden_links(db, tmp_path, monkeypatch):
    """The exported note wiki-links to a co-participant's existing note — no names."""
    from crm_mcp import vault_export

    monkeypatch.setattr(vault_export, "VAULT_ROOT", tmp_path)
    a, b = await _seed_pair(db, name_a="Ada Lovelace", name_b="Bob Reyes")
    await _seed_shared_episode(db, a, b, "Quarterly planning on Aurora.")
    await build_context(db)

    # Bob's note already exists in the vault.
    b_short = vault_export._short_id(b)
    b_path = f"{vault_export.REPORT_PREFIX}2026-12-20-CIRM-Person-{b_short}.md"
    await db.execute(
        """INSERT INTO vault_exports (person_id, note_path, content_hash)
           VALUES ($1::uuid, $2, 'hash')""",
        b, b_path,
    )

    note = await vault_export.build_note(db, a)
    content = note["content"]
    # Obsidian wiki-links use the filename stem, never the folder path.
    stem = f"2026-12-20-CIRM-Person-{b_short}"
    assert f"- [[{stem}|CIRM brief {b_short}]] — co-participant" in content
    assert "Bob Reyes" not in content   # related person names stay redacted
    assert b not in content             # full UUIDs are never exported
    assert note["counts"]["hidden_links"] == 1
