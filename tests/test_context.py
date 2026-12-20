"""Contextual layer tests: mentions, embeddings, ontology concept grounding."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from crm_mcp.context import build_context, episode_entities, person_context
from crm_mcp.ingest import extract_meta
from crm_mcp.ontology import alias_map, load_taxonomy


class _Event:
    def __init__(self, platform: str, metadata: dict):
        self.platform = platform
        self.metadata = metadata


# --- platform mapping (read-only, all chat platforms) ------------------------

@pytest.mark.parametrize("platform,metadata,expected_thread", [
    ("whatsapp", {"chat_jid": "193681600594062@lid"}, "193681600594062@lid"),
    ("telegram", {"chat_id": 370338255}, "370338255"),
    ("weixin", {"chat_id": "o9cq808q9uXMMiOIDxFufnT7xbyU"}, "o9cq808q9uXMMiOIDxFufnT7xbyU"),
    ("weixin", {"room_wxid": "12345@chatroom"}, "12345@chatroom"),
    ("slack", {"channel_id": "C0123", "thread_ts": "1600000000.000100"}, "C0123:1600000000.000100"),
    ("discord", {"parent_channel_id": "999", "channel_id": "1000"}, "999"),
    ("feishu", {"chat_id": "oc_c4d8b03c"}, "oc_c4d8b03c"),
    ("email", {"message_id": "<a@b>"}, "<a@b>"),
    ("signal", {"thread_id": "uuid-1"}, "uuid-1"),  # unknown platform: fallback
])
def test_extract_meta_maps_all_chat_platforms(platform, metadata, expected_thread):
    meta = extract_meta(_Event(platform, metadata))
    assert meta.channel == platform
    assert meta.thread_id == expected_thread


def test_readonly_platforms_no_outbound_capability():
    """CIRM never sends or triggers anything on a platform: guard in code.

    The ingest/context/link/ontology/semantic layers may map channel names in
    prose, but must never import a platform SDK or a network client. (Notion
    via httpx in writes.py is CIRM's own approvals gate, not a chat platform.)
    """
    import re
    src_root = Path(__file__).resolve().parents[1] / "src" / "crm_mcp"
    import_re = re.compile(
        r"^\s*(?:import|from)\s+(httpx|requests|urllib3?|socket|slack_sdk|discord|"
        r"telethon|pyrogram|smtplib|aiohttp|websockets)\b",
        re.MULTILINE,
    )
    watched = ["ingest.py", "context.py", "links.py", "ontology.py",
               "semantic.py", "promote.py", "vault_export.py"]
    for name in watched:
        text = (src_root / name).read_text(encoding="utf-8")
        assert not import_re.search(text), (
            f"{name} imports an outbound/platform capability — CIRM is read-only"
        )


# --- build_context: mentions + embeddings ------------------------------------

async def _seed_entities(db):
    org = await db.fetchval("INSERT INTO organizations (name) VALUES ('Acme Labs') RETURNING id")
    proj = await db.fetchval(
        "INSERT INTO projects (name) VALUES ('Aurora') RETURNING id"
    )
    ada = await db.fetchval(
        "INSERT INTO persons (display_name) VALUES ('Ada Lovelace') RETURNING id"
    )
    bob = await db.fetchval(
        "INSERT INTO persons (display_name) VALUES ('Bob Reyes') RETURNING id"
    )
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'telegram','@ada')", ada
    )
    return str(org), str(proj), str(ada), str(bob)


async def _seed_episode(db, ada, bob, contents, channel="whatsapp"):
    msg_ids = []
    for i, content in enumerate(contents):
        msg_ids.append(await db.fetchval(
            """INSERT INTO raw_messages (channel, thread_id, direction, sender_handle,
                                         content, ts, message_key)
               VALUES ($1,'t1','in','@ada',$2, now() - interval '25 hours', $3) RETURNING id""",
            channel, content, f"m{i}-{content[:10]}",
        ))
    return await db.fetchval(
        """INSERT INTO episodes (participant_ids, topic, summary, key_points, source_message_ids)
           VALUES ($1::uuid[], 'kickoff', 'Planning session', '["scope agreed"]'::jsonb, $2)
           RETURNING id""",
        [str(ada), str(bob)], msg_ids,
    )


async def test_build_context_records_mentions_and_embedding(db):
    org, proj, ada, bob = await _seed_entities(db)
    await _seed_episode(db, ada, bob, [
        "Kickoff with Acme Labs about the Aurora project scope.",
        "ada will draft the plan.",
    ])
    result = await build_context(db)
    assert result["episodes_embedded"] == 1
    assert result["mentions_recorded"] >= 4  # 2 participants + org + project

    mentions = await db.fetch("SELECT * FROM entity_mentions")
    kinds = {(m["entity_type"], str(m["entity_id"])) for m in mentions}
    assert ("org", org) in kinds
    assert ("project", proj) in kinds
    assert ("person", ada) in kinds
    assert ("person", bob) in kinds

    row = await db.fetchrow("SELECT embedding IS NOT NULL AS has FROM episodes")
    assert row["has"] is True

    # Idempotent: nothing left to contextualise.
    again = await build_context(db)
    assert again["episodes_embedded"] == 0


async def test_episode_entities_and_person_context(db):
    org, proj, ada, bob = await _seed_entities(db)
    await _seed_episode(db, ada, bob, ["Meeting with Acme Labs re Aurora."])
    await build_context(db)
    ep_id = await db.fetchval("SELECT id::text FROM episodes LIMIT 1")
    entities = await episode_entities(db, ep_id)
    types = {e["entity_type"] for e in entities}
    assert {"person", "org", "project"} <= types

    brief = await person_context(db, ada)
    assert brief["episodes_touched"] >= 1
    assert any(link["entity_type"] == "org" for link in brief["entity_links"])


# --- ontology-shadow taxonomy grounding --------------------------------------

def _write_taxonomy(tmp_path: Path) -> Path:
    taxonomy = {
        "version": 3,
        "types": {
            "integration": {"aliases": ["connector"], "parent": "entity"},
            "agent": {"aliases": ["bot"], "parent": "entity"},
        },
    }
    path = tmp_path / "taxonomy.json"
    path.write_text(json.dumps(taxonomy), encoding="utf-8")
    return path


def test_alias_map_prefers_preflabel_and_drops_ambiguity():
    taxonomy = {"types": {
        "integration": {"aliases": ["connector", "bridge"]},
        "bridge_type": {"aliases": ["bridge"]},
        "agent": {},
    }}
    lookup = alias_map(taxonomy)
    assert lookup["connector"] == "integration"
    assert lookup["agent"] == "agent"  # prefLabel maps to itself
    assert "bridge" not in lookup      # ambiguous alias is dropped, never guessed


def test_load_taxonomy_fail_modes(tmp_path):
    assert load_taxonomy(None) == {}  # unset → graceful degradation
    missing = tmp_path / "nope.json"
    with pytest.raises(RuntimeError):
        load_taxonomy(missing)  # set but missing → fail loudly
    bad = tmp_path / "bad.json"
    bad.write_text("[]", encoding="utf-8")
    with pytest.raises(RuntimeError):
        load_taxonomy(bad)  # set but wrong shape → fail loudly


async def test_concept_mentions_and_embedding_grounding(db, tmp_path, monkeypatch):
    tax_path = _write_taxonomy(tmp_path)
    monkeypatch.setenv("CIRM_ONTOLOGY_TAXONOMY", str(tax_path))
    org, proj, ada, bob = await _seed_entities(db)
    await _seed_episode(db, ada, bob, [
        "Wire the connector to the gateway via a bot.",
    ], channel="slack")
    result = await build_context(db)
    assert result["taxonomy_labels"] >= 2
    assert result["concepts_recorded"] >= 2  # connector + bot matched

    rows = await db.fetch("SELECT * FROM concept_mentions")
    labels = {r["label"] for r in rows}
    assert labels == {"integration", "agent"}
    surfaces = {r["matched_alias"] for r in rows}
    assert surfaces == {"connector", "bot"}

    # Without a taxonomy, the same pipeline degrades gracefully.
    monkeypatch.delenv("CIRM_ONTOLOGY_TAXONOMY")
    await db.execute("UPDATE episodes SET embedding = NULL")
    await db.execute("TRUNCATE concept_mentions")
    plain = await build_context(db)
    assert plain["concepts_recorded"] == 0
    assert plain["taxonomy_labels"] == 0


# --- shadow corpus export (T0 feed) ------------------------------------------

async def test_shadow_corpus_export_fails_closed(db, monkeypatch, tmp_path):
    from crm_mcp.ontology import export_shadow_corpus

    monkeypatch.delenv("CIRM_SHADOW_CORPUS_DIR", raising=False)
    with pytest.raises(RuntimeError):
        await export_shadow_corpus(db)  # no directory configured

    # Never at or under the live vault root.
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    monkeypatch.setenv("CIRM_VAULT_ROOT", str(vault_dir))
    with pytest.raises(RuntimeError):
        await export_shadow_corpus(db, out_dir=vault_dir / "corpus")
    with pytest.raises(RuntimeError):
        await export_shadow_corpus(db, out_dir=vault_dir)  # the vault itself
    assert not (vault_dir / "corpus").exists()


async def test_shadow_corpus_export_is_redacted(db, tmp_path, monkeypatch):
    from crm_mcp.ontology import export_shadow_corpus

    out_dir = tmp_path / "corpus"
    org, proj, ada, bob = await _seed_entities(db)
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'email','ada@acme.io')",
        ada,
    )
    await _seed_episode(db, ada, bob, [
        "Aurora Ventures signed with Acme Labs about the Aurora project.",
    ], channel="email")
    await build_context(db)

    monkeypatch.setenv("CIRM_VAULT_ROOT", str(tmp_path / "vault"))
    result = await export_shadow_corpus(db, out_dir=out_dir)
    assert result["episodes_exported"] == 1
    files = list(out_dir.glob("cirm-episode-*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "ada@acme.io" not in text        # handles never exported
    assert "@ada" not in text
    assert "Ada Lovelace" not in text       # names never exported
    assert "Bob Reyes" not in text
    assert "Kickoff with Acme Labs" not in text  # raw message text never verbatim
    assert "[cirm-person-" in text          # structural participant ids only
