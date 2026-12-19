-- Schema v2.1 compatibility (v0.4.0)
--
-- Maps CIRM's promotable entities onto the vault frontmatter contract
-- (docs/VAULT_SCHEMA.md, vault-schema-v2 2.1.x) so any row can be rendered as a
-- conformant note and consumed by the Graphify bridge without translation.
--
-- Column names follow the Graphify bridge mapping, not the bare frontmatter
-- keys, because CIRM already uses `status` / `created_at` for other meanings:
--
--   frontmatter  -> column          rule
--   type         -> vault_type      fixed per table (generated)
--   created      -> vault_created   REAL source date: earliest source message
--                                   ts. Never insert/sync time. NULL when no
--                                   source exists ("a missing date is more
--                                   honest than a fabricated one").
--   status       -> vault_status    derived from CIRM state (generated) except
--                                   episodes, which are editable
--   domain       -> vault_domain    default 'knowledge' (CIRM notes land in
--                                   Knowledge/); override per row to
--                                   another domain deliberately (see 009)
--   tags         -> tags            recommended, never required
--
-- `created_at` keeps its existing meaning: system insert time (equivalent to
-- `synced`). Retention TTLs still run on it. Do not export it as `created`.
--
-- Dates are UTC calendar dates, matching vault_export.py.
-- `stage` is deprecated in Schema v2 and is intentionally not modelled.
-- raw_messages is the immutable ledger and is never exported; it is untouched.

-- 1. Vocabularies (single DB-side source; mirrored in crm_mcp/schema_v2.py,
--    and a test fails if the two drift).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'vault_type') THEN
        CREATE DOMAIN vault_type AS TEXT CHECK (VALUE IN (
            'entity','concept','comparison','query','moc','index','report','raw',
            'distilled','template','daily','meeting-notes','handoff','system',
            'reference','guide','plan','analysis','log','database','project-note',
            'project-review','workflow','wiki'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'vault_status') THEN
        CREATE DOMAIN vault_status AS TEXT CHECK (VALUE IN (
            'unprocessed','active','draft','shipped','published','archived'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'vault_domain') THEN
        CREATE DOMAIN vault_domain AS TEXT CHECK (VALUE IN (
            'knowledge','system','work','personal'));
    END IF;
END $$;

-- 2. persons -> entity
ALTER TABLE persons
    ADD COLUMN IF NOT EXISTS vault_type vault_type
        GENERATED ALWAYS AS ('entity') STORED,
    ADD COLUMN IF NOT EXISTS vault_status vault_status
        GENERATED ALWAYS AS (
            CASE WHEN merged_into IS NOT NULL THEN 'archived' ELSE 'active' END
        ) STORED,
    ADD COLUMN IF NOT EXISTS vault_domain vault_domain NOT NULL DEFAULT 'knowledge',
    ADD COLUMN IF NOT EXISTS vault_created DATE,
    ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';

-- 3. episodes -> meeting-notes (reconstructed conversation record)
ALTER TABLE episodes
    ADD COLUMN IF NOT EXISTS vault_type vault_type
        GENERATED ALWAYS AS ('meeting-notes') STORED,
    ADD COLUMN IF NOT EXISTS vault_status vault_status NOT NULL DEFAULT 'active',
    ADD COLUMN IF NOT EXISTS vault_domain vault_domain NOT NULL DEFAULT 'knowledge',
    ADD COLUMN IF NOT EXISTS vault_created DATE,
    ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';

-- 4. memories -> distilled. Status mirrors the epistemic gate:
--    verified/stated = active; inferred/temporary = unprocessed (excluded from
--    "current knowledge" graphs); expired or superseded = archived.
ALTER TABLE memories
    ADD COLUMN IF NOT EXISTS vault_type vault_type
        GENERATED ALWAYS AS ('distilled') STORED,
    ADD COLUMN IF NOT EXISTS vault_status vault_status
        GENERATED ALWAYS AS (
            CASE
                WHEN superseded_by IS NOT NULL OR epistemic = 'expired' THEN 'archived'
                WHEN epistemic IN ('verified','stated') THEN 'active'
                ELSE 'unprocessed'
            END
        ) STORED,
    ADD COLUMN IF NOT EXISTS vault_domain vault_domain NOT NULL DEFAULT 'knowledge',
    ADD COLUMN IF NOT EXISTS vault_created DATE,
    ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';

-- 5. commitments -> plan. open = active, done = shipped, else archived.
ALTER TABLE commitments
    ADD COLUMN IF NOT EXISTS vault_type vault_type
        GENERATED ALWAYS AS ('plan') STORED,
    ADD COLUMN IF NOT EXISTS vault_status vault_status
        GENERATED ALWAYS AS (
            CASE status
                WHEN 'open' THEN 'active'
                WHEN 'done' THEN 'shipped'
                ELSE 'archived'
            END
        ) STORED,
    ADD COLUMN IF NOT EXISTS vault_domain vault_domain NOT NULL DEFAULT 'knowledge',
    ADD COLUMN IF NOT EXISTS vault_created DATE,
    ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';

-- 6. vault_exports -> report in the report folder (type/location rule;
--    migration 009 makes the folder configurable).
--    The export date IS the note's authorship date, so it is a real source.
ALTER TABLE vault_exports
    ADD COLUMN IF NOT EXISTS vault_type vault_type
        GENERATED ALWAYS AS ('report') STORED,
    ADD COLUMN IF NOT EXISTS vault_domain vault_domain
        GENERATED ALWAYS AS ('knowledge') STORED,
    ADD COLUMN IF NOT EXISTS vault_created DATE
        GENERATED ALWAYS AS ((exported_at AT TIME ZONE 'UTC')::date) STORED;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'vault_exports_report_path') THEN
        ALTER TABLE vault_exports ADD CONSTRAINT vault_exports_report_path
            CHECK (note_path LIKE 'Knowledge/20-Reports/%' AND note_path NOT LIKE '%..%');
    END IF;
END $$;

-- 7. vault_created from source messages (memories, commitments, episodes).
--    Fires on insert and whenever source_message_ids changes. An explicit
--    caller-supplied date is kept only when no source message resolves.
CREATE OR REPLACE FUNCTION cirm_v2_source_created() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    src TIMESTAMPTZ;
BEGIN
    IF NEW.source_message_ids IS NOT NULL AND cardinality(NEW.source_message_ids) > 0 THEN
        SELECT min(ts) INTO src FROM raw_messages WHERE id = ANY (NEW.source_message_ids);
    END IF;
    IF src IS NOT NULL THEN
        NEW.vault_created := (src AT TIME ZONE 'UTC')::date;
    ELSIF TG_TABLE_NAME = 'episodes' AND NEW.vault_created IS NULL THEN
        -- started_at is extracted from the conversation itself, not insert time.
        NEW.vault_created := (NEW.started_at AT TIME ZONE 'UTC')::date;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS memories_v2_created ON memories;
CREATE TRIGGER memories_v2_created
    BEFORE INSERT OR UPDATE OF source_message_ids ON memories
    FOR EACH ROW EXECUTE FUNCTION cirm_v2_source_created();

DROP TRIGGER IF EXISTS commitments_v2_created ON commitments;
CREATE TRIGGER commitments_v2_created
    BEFORE INSERT OR UPDATE OF source_message_ids ON commitments
    FOR EACH ROW EXECUTE FUNCTION cirm_v2_source_created();

DROP TRIGGER IF EXISTS episodes_v2_created ON episodes;
CREATE TRIGGER episodes_v2_created
    BEFORE INSERT OR UPDATE OF source_message_ids, started_at ON episodes
    FOR EACH ROW EXECUTE FUNCTION cirm_v2_source_created();

-- 8. persons.vault_created = earliest message seen from any of their handles.
--    Monotonic: only ever moves earlier (late backfills correct it). Set-based
--    and idempotent; the promotion cycle calls it, and it is safe to re-run.
--    Handle match ignores channel because auto-created handles use 'unknown'.
CREATE OR REPLACE FUNCTION cirm_v2_refresh_person_created() RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    n integer;
BEGIN
    WITH first_seen AS (
        SELECT h.person_id, (min(r.ts) AT TIME ZONE 'UTC')::date AS d
        FROM handles h
        JOIN raw_messages r ON r.sender_handle = h.handle
        GROUP BY h.person_id
    )
    UPDATE persons p SET vault_created = f.d
    FROM first_seen f
    WHERE p.id = f.person_id
      AND (p.vault_created IS NULL OR p.vault_created > f.d);
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

CREATE INDEX IF NOT EXISTS idx_raw_sender_ts ON raw_messages (sender_handle, ts);

-- 9. Backfill existing rows from real sources only. Rows with no resolvable
--    source stay NULL and are reported by `crm-mcp schema-check`.
UPDATE memories m SET vault_created =
    (SELECT (min(r.ts) AT TIME ZONE 'UTC')::date
     FROM raw_messages r WHERE r.id = ANY (m.source_message_ids))
WHERE m.vault_created IS NULL;

UPDATE commitments c SET vault_created =
    (SELECT (min(r.ts) AT TIME ZONE 'UTC')::date
     FROM raw_messages r WHERE r.id = ANY (c.source_message_ids))
WHERE c.vault_created IS NULL;

UPDATE episodes e SET vault_created = COALESCE(
    (SELECT (min(r.ts) AT TIME ZONE 'UTC')::date
     FROM raw_messages r WHERE r.id = ANY (e.source_message_ids)),
    (e.started_at AT TIME ZONE 'UTC')::date)
WHERE e.vault_created IS NULL;

SELECT cirm_v2_refresh_person_created();

-- 10. Graphify-ready read model: one row per promotable entity with the
--     Schema v2 axes. `current_knowledge` applies the default Graphify filter
--     (archived and unprocessed excluded).
CREATE OR REPLACE VIEW cirm_v2_nodes AS
    SELECT 'person'::text AS entity, id::text AS entity_id, vault_type, vault_created,
           vault_domain, vault_status, tags
    FROM persons
    UNION ALL
    SELECT 'episode', id::text, vault_type, vault_created, vault_domain, vault_status, tags
    FROM episodes
    UNION ALL
    SELECT 'memory', id::text, vault_type, vault_created, vault_domain, vault_status, tags
    FROM memories
    UNION ALL
    SELECT 'commitment', id::text, vault_type, vault_created, vault_domain, vault_status, tags
    FROM commitments
    UNION ALL
    SELECT 'vault_export', id::text, vault_type, vault_created, vault_domain,
           'active'::vault_status, ARRAY['cirm','crm-promotion']::text[]
    FROM vault_exports;

CREATE OR REPLACE VIEW cirm_v2_current_knowledge AS
    SELECT * FROM cirm_v2_nodes WHERE vault_status NOT IN ('archived','unprocessed');
