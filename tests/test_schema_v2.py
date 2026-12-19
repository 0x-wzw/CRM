"""Schema v2.1 compatibility (migration 008 + crm_mcp.schema_v2)."""
import os
import pathlib
import uuid
from datetime import datetime, timezone

import asyncpg
import pytest

from crm_mcp import schema_v2
from crm_mcp.vault_export import build_frontmatter, build_note

ROOT = pathlib.Path(__file__).parent.parent
MIGRATIONS = ROOT / "migrations"


async def _msg(db, ts: datetime, handle: str = "+60123456789", key: str | None = None) -> int:
    return await db.fetchval(
        """INSERT INTO raw_messages (channel, thread_id, direction, sender_handle,
                                     content, ts, message_key)
           VALUES ('whatsapp','t1','in',$1,'hi',$2,$3) RETURNING id""",
        handle, ts, key or str(uuid.uuid4()),
    )


async def _person(db, name: str = "Ada") -> uuid.UUID:
    return await db.fetchval("INSERT INTO persons (display_name) VALUES ($1) RETURNING id", name)


# --- vocabulary: DB and Python never drift -------------------------------

async def test_db_vocabularies_match_python(db):
    vocab = await schema_v2.db_vocabularies(db)
    assert vocab["vault_type"] == set(schema_v2.TYPES)
    assert vocab["vault_status"] == set(schema_v2.STATUSES)
    assert "vault_domain" not in vocab  # slug check since migration 009


async def test_table_types_match_generated_columns(db):
    pid = await _person(db)
    assert await db.fetchval("SELECT vault_type FROM persons WHERE id=$1", pid) == "entity"
    for table, expected in schema_v2.TABLE_TYPES.items():
        default = await db.fetchval(
            """SELECT generation_expression FROM information_schema.columns
               WHERE table_name=$1 AND column_name='vault_type'""", table)
        assert expected in default, (table, default)


async def test_invalid_domain_rejected(db):
    pid = await _person(db)
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute("UPDATE persons SET vault_domain='Not A Slug' WHERE id=$1", pid)
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute("UPDATE persons SET vault_domain='' WHERE id=$1", pid)
    # Deployment-specific domains are allowed by the DB; the app validates membership.
    await db.execute("UPDATE persons SET vault_domain='acme' WHERE id=$1", pid)


async def test_generated_columns_cannot_be_written(db):
    pid = await _person(db)
    with pytest.raises(asyncpg.GeneratedAlwaysError):
        await db.execute("UPDATE persons SET vault_status='published' WHERE id=$1", pid)


# --- created: real source date, never insert time ------------------------

async def test_memory_created_from_source_message_not_insert_time(db):
    pid = await _person(db)
    old = datetime(2025, 3, 4, 10, 0, tzinfo=timezone.utc)
    m1 = await _msg(db, datetime(2025, 5, 1, tzinfo=timezone.utc))
    m0 = await _msg(db, old)
    created = await db.fetchval(
        """INSERT INTO memories (person_id, content, epistemic, source_message_ids)
           VALUES ($1,'likes tea','stated',$2) RETURNING vault_created""",
        pid, [m1, m0],
    )
    assert created.isoformat() == "2025-03-04"


async def test_no_source_means_null_not_fabricated(db):
    pid = await _person(db)
    created = await db.fetchval(
        "INSERT INTO memories (person_id, content) VALUES ($1,'x') RETURNING vault_created", pid)
    assert created is None
    assert await db.fetchval("SELECT vault_created FROM persons WHERE id=$1", pid) is None


async def test_commitment_and_episode_dates(db):
    pid = await _person(db)
    mid = await _msg(db, datetime(2024, 12, 31, 23, 0, tzinfo=timezone.utc))
    c = await db.fetchval(
        """INSERT INTO commitments (owner_person, what, direction, source_message_ids)
           VALUES ($1,'send deck','we_owe',$2) RETURNING vault_created""", pid, [mid])
    assert c.isoformat() == "2024-12-31"
    e = await db.fetchval(
        """INSERT INTO episodes (participant_ids, started_at)
           VALUES ($1, '2024-06-02T08:00:00Z') RETURNING vault_created""", [pid])
    assert e.isoformat() == "2024-06-02"


async def test_updating_sources_redates(db):
    pid = await _person(db)
    a = await _msg(db, datetime(2025, 1, 10, tzinfo=timezone.utc))
    b = await _msg(db, datetime(2024, 1, 10, tzinfo=timezone.utc))
    mid = await db.fetchval(
        """INSERT INTO memories (person_id, content, source_message_ids)
           VALUES ($1,'x',$2) RETURNING id""", pid, [a])
    await db.execute("UPDATE memories SET source_message_ids=$2 WHERE id=$1", mid, [a, b])
    assert (await db.fetchval("SELECT vault_created FROM memories WHERE id=$1", mid)).year == 2024


async def test_person_created_is_earliest_message_and_monotonic(db):
    pid = await _person(db)
    await db.execute(
        "INSERT INTO handles (person_id, channel, handle) VALUES ($1,'unknown','+60111')", pid)
    await _msg(db, datetime(2025, 2, 2, tzinfo=timezone.utc), handle="+60111")
    assert await db.fetchval("SELECT cirm_v2_refresh_person_created()") == 1
    assert (await db.fetchval("SELECT vault_created FROM persons WHERE id=$1", pid)).isoformat() == "2025-02-02"
    # Late backfill of an older message moves it earlier; a newer one never moves it later.
    await _msg(db, datetime(2023, 7, 7, tzinfo=timezone.utc), handle="+60111")
    await _msg(db, datetime(2026, 1, 1, tzinfo=timezone.utc), handle="+60111")
    await db.fetchval("SELECT cirm_v2_refresh_person_created()")
    assert (await db.fetchval("SELECT vault_created FROM persons WHERE id=$1", pid)).isoformat() == "2023-07-07"
    assert await db.fetchval("SELECT cirm_v2_refresh_person_created()") == 0


# --- status: derived from CIRM state -------------------------------------

@pytest.mark.parametrize("epistemic,expected", [
    ("verified", "active"), ("stated", "active"),
    ("inferred", "unprocessed"), ("temporary", "unprocessed"), ("expired", "archived"),
])
async def test_memory_status_mirrors_epistemic_gate(db, epistemic, expected):
    pid = await _person(db)
    s = await db.fetchval(
        "INSERT INTO memories (person_id, content, epistemic) VALUES ($1,'x',$2) RETURNING vault_status",
        pid, epistemic)
    assert s == expected


async def test_superseded_memory_archived(db):
    pid = await _person(db)
    new = await db.fetchval(
        "INSERT INTO memories (person_id, content, epistemic) VALUES ($1,'new','verified') RETURNING id", pid)
    old = await db.fetchval(
        "INSERT INTO memories (person_id, content, epistemic, superseded_by) VALUES ($1,'old','verified',$2) RETURNING vault_status",
        pid, new)
    assert old == "archived"


@pytest.mark.parametrize("status,expected", [
    ("open", "active"), ("done", "shipped"), ("cancelled", "archived"), ("expired", "archived"),
])
async def test_commitment_status_mapping(db, status, expected):
    pid = await _person(db)
    s = await db.fetchval(
        """INSERT INTO commitments (owner_person, what, direction, status)
           VALUES ($1,'x','we_owe',$2) RETURNING vault_status""", pid, status)
    assert s == expected


async def test_merged_person_archived_and_current_knowledge_view(db):
    keep = await _person(db, "Keep")
    gone = await db.fetchval(
        "INSERT INTO persons (display_name, merged_into) VALUES ('Gone',$1) RETURNING id", keep)
    await db.execute(
        "INSERT INTO memories (person_id, content, epistemic) VALUES ($1,'guess','inferred')", keep)
    current = {r["entity_id"] for r in await db.fetch("SELECT entity_id FROM cirm_v2_current_knowledge")}
    assert str(keep) in current and str(gone) not in current
    assert await db.fetchval(
        "SELECT count(*) FROM cirm_v2_current_knowledge WHERE entity='memory'") == 0


@pytest.mark.parametrize("bad", ["/etc/x.md", "Knowledge/../x.md", "Knowledge/x.txt", "a\\b.md"])
async def test_vault_export_path_must_be_safe(db, bad):
    pid = await _person(db)
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute(
            "INSERT INTO vault_exports (person_id, note_path, content_hash) VALUES ($1,$2,'h')", pid, bad)


async def test_vault_export_row_is_a_report(db):
    pid = await _person(db)
    row = await db.fetchrow(
        """INSERT INTO vault_exports (person_id, note_path, content_hash)
           VALUES ($1,'Knowledge/20-Reports/x.md','h') RETURNING vault_type, vault_domain, vault_created""", pid)
    assert row["vault_type"] == "report" and row["vault_domain"] == "knowledge"
    assert row["vault_created"] is not None


# --- frontmatter validator ------------------------------------------------

def test_validator_accepts_cirm_report():
    fm = {"type": "report", "created": "2026-12-13", "domain": "knowledge",
          "status": "active", "tags": ["cirm"]}
    assert schema_v2.validate_frontmatter(fm, f"{schema_v2.REPORT_DIR}a.md")["errors"] == []


@pytest.mark.parametrize("fm,path,err", [
    ({"created": "2026-01-01", "domain": "knowledge", "status": "active"}, "Knowledge/a.md", "missing:type"),
    ({"type": "note", "created": "2026-01-01", "domain": "knowledge", "status": "active"}, "Knowledge/a.md", "invalid_type:note"),
    ({"type": "report", "created": "2026-01-01", "domain": "knowledge", "status": "active"}, "People/a.md", "type_path_mismatch:report"),
    ({"type": "report", "created": "13/12/2026", "domain": "knowledge", "status": "active"}, "Knowledge/20-Reports/a.md", "invalid_created:13/12/2026"),
    ({"type": "report", "created": "2026-01-01", "domain": "knowledge"}, "Knowledge/20-Reports/a.md", "missing:status"),
    ({"type": "report", "created": "2026-01-01", "domain": "knowledge", "status": "done"}, "Knowledge/20-Reports/a.md", "invalid_status:done"),
    ({"type": "reference", "created": "2026-01-01", "synced": "2026-01-01", "domain": "system"}, "System/a.md", "created_copied_from_synced"),
])
def test_validator_errors(fm, path, err):
    assert err in schema_v2.validate_frontmatter(fm, path)["errors"]


def test_validator_tracks_overrides_separately():
    fm = {"type": "reference", "created": "2026-01-01", "domain": "work", "stage": "x"}
    r = schema_v2.validate_frontmatter(fm, "System/a.md")
    assert r["errors"] == []
    assert {"domain_override:work!=system", "no_tags", "deprecated:stage"} <= set(r["warnings"])


def test_unknown_domain_is_an_error_by_default():
    fm = {"type": "reference", "created": "2026-01-01", "domain": "zz-undeclared", "tags": ["x"]}
    assert "invalid_domain:zz-undeclared" in schema_v2.validate_frontmatter(fm, "System/a.md")["errors"]


# --- deployment configuration --------------------------------------------

def test_domains_extend_from_env():
    d = schema_v2.load_domains({"CIRM_VAULT_DOMAINS": "acme, lab-2"})
    assert d == schema_v2.BASE_DOMAINS | {"acme", "lab-2"}


@pytest.mark.parametrize("bad", ["Acme", "a b", "9x", "x" * 40])
def test_domains_must_be_slugs(bad):
    with pytest.raises(ValueError):
        schema_v2.load_domains({"CIRM_VAULT_DOMAINS": bad})


def test_folder_domains_from_env_most_specific_first():
    env = {"CIRM_VAULT_DOMAINS": "acme", "CIRM_VAULT_FOLDER_DOMAINS": "Work/Acme=acme"}
    rules = schema_v2.load_folder_domains(env)
    assert rules[0] == ("Work/Acme/", "acme")
    assert dict(rules)["Work/"] == "work"


@pytest.mark.parametrize("env", [
    {"CIRM_VAULT_FOLDER_DOMAINS": "Work/Acme/=acme"},          # domain not declared
    {"CIRM_VAULT_FOLDER_DOMAINS": "Work/Acme/"},               # no '='
    {"CIRM_VAULT_DOMAINS": "acme", "CIRM_VAULT_FOLDER_DOMAINS": "../x=acme"},
])
def test_folder_domains_rejects_bad_rules(env):
    with pytest.raises(ValueError):
        schema_v2.load_folder_domains(env)


def test_report_dir_from_env():
    assert schema_v2.load_report_dir({}) == "Knowledge/20-Reports/"
    assert schema_v2.load_report_dir({"CIRM_VAULT_REPORT_DIR": "Notes/CRM"}) == "Notes/CRM/"
    for bad in ("/abs", "a/../b"):
        with pytest.raises(ValueError):
            schema_v2.load_report_dir({"CIRM_VAULT_REPORT_DIR": bad})


def test_daily_domain_exempt():
    r = schema_v2.validate_frontmatter({"type": "daily", "created": "2026-01-01", "tags": ["d"]}, "Daily/2026-01-01.md")
    assert r["errors"] == []


def test_exporter_frontmatter_fails_closed_outside_reports():
    with pytest.raises(ValueError, match="type_path_mismatch"):
        build_frontmatter("T", "2026-12-13", "abc", [], note_path="People/x.md")


async def test_exported_note_is_conformant(db):
    pid = await _person(db)
    note = await build_note(db, str(pid), created="2026-12-13")
    fm_block = note["content"].split("---")[1]
    fm = {}
    for line in fm_block.strip().splitlines():
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip()
    assert schema_v2.validate_frontmatter(fm, note["note_path"])["errors"] == []


async def test_schema_report(db):
    pid = await _person(db)
    await db.execute("INSERT INTO memories (person_id, content) VALUES ($1,'x')", pid)
    r = await schema_v2.schema_report(db)
    assert r["conformant"] is True
    assert r["entities"]["person"]["missing_created"] == 1
    assert r["undateable"] == 2


# --- migration on a populated pre-008 database ---------------------------

async def test_migration_backfills_existing_rows():
    """Apply 001-007, insert legacy rows, then 008: dates come from sources."""
    admin = await asyncpg.connect(os.environ["CRM_DB_URL"])
    schema = f"mig_{uuid.uuid4().hex[:8]}"
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
        conn = await asyncpg.connect(os.environ["CRM_DB_URL"],
                                     server_settings={"search_path": f"{schema},public"})
        try:
            for f in sorted(MIGRATIONS.glob("*.sql")):
                if f.name >= "008":
                    break
                await conn.execute(f.read_text())
            pid = await conn.fetchval("INSERT INTO persons (display_name) VALUES ('Old') RETURNING id")
            await conn.execute("INSERT INTO handles (person_id, channel, handle) VALUES ($1,'unknown','h1')", pid)
            mid = await conn.fetchval(
                """INSERT INTO raw_messages (channel, thread_id, direction, sender_handle, content, ts, message_key)
                   VALUES ('whatsapp','t','in','h1','x','2024-04-05T01:00:00Z','k') RETURNING id""")
            await conn.execute(
                "INSERT INTO memories (person_id, content, epistemic, source_message_ids) VALUES ($1,'m','stated',$2)",
                pid, [mid])
            await conn.execute(
                "INSERT INTO memories (person_id, content) VALUES ($1,'no source')", pid)
            await conn.execute(
                "INSERT INTO episodes (participant_ids, started_at) VALUES ($1,'2024-03-01T00:00:00Z')", [pid])

            await conn.execute((MIGRATIONS / "008_schema_v2.sql").read_text())

            assert (await conn.fetchval("SELECT vault_created FROM persons")).isoformat() == "2024-04-05"
            dated = await conn.fetch("SELECT content, vault_created, vault_status FROM memories ORDER BY content")
            assert dated[0]["vault_created"].isoformat() == "2024-04-05" and dated[0]["vault_status"] == "active"
            assert dated[1]["vault_created"] is None and dated[1]["vault_status"] == "unprocessed"
            assert (await conn.fetchval("SELECT vault_created FROM episodes")).isoformat() == "2024-03-01"
        finally:
            await conn.close()
    finally:
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()
