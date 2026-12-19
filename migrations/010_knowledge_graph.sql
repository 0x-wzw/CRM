-- CIRM knowledge graph (v0.6.0).
--
-- Completes the edge table sketched in 001: organizations and projects are
-- first-class nodes, and edges are typed, epistemic, and append-only.
-- Corrections supersede an edge; they do not delete it.
--
-- Node type tokens stay person | org | project so existing edges keep working.
-- New edges must use the closed relation vocabulary (enforced on INSERT).
-- Legacy rows are left in place; the trigger does not rewrite them.

CREATE TABLE IF NOT EXISTS organizations (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    merged_into UUID REFERENCES organizations(id)
);

CREATE TABLE IF NOT EXISTS projects (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name             TEXT NOT NULL,
    organization_id  UUID REFERENCES organizations(id),
    status           TEXT NOT NULL DEFAULT 'open'
                     CHECK (status IN ('open','paused','closed')),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    merged_into      UUID REFERENCES projects(id)
);

ALTER TABLE edges
    ADD COLUMN IF NOT EXISTS epistemic        TEXT NOT NULL DEFAULT 'stated',
    ADD COLUMN IF NOT EXISTS confidence       REAL,
    ADD COLUMN IF NOT EXISTS source_memory_id UUID REFERENCES memories(id),
    ADD COLUMN IF NOT EXISTS source_episode_id UUID REFERENCES episodes(id),
    ADD COLUMN IF NOT EXISTS superseded_by    BIGINT REFERENCES edges(id),
    ADD COLUMN IF NOT EXISTS updated_at       TIMESTAMPTZ NOT NULL DEFAULT now();

ALTER TABLE edges DROP CONSTRAINT IF EXISTS edges_epistemic_check;
ALTER TABLE edges
    ADD CONSTRAINT edges_epistemic_check
    CHECK (epistemic IN ('verified','stated','inferred'));

-- The original UNIQUE included superseded rows, which would block a correction
-- that restates the same relationship. Only one active edge per key is allowed.
DO $$
DECLARE
    con text;
BEGIN
    FOR con IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'edges'::regclass AND contype = 'u'
    LOOP
        EXECUTE format('ALTER TABLE edges DROP CONSTRAINT %I', con);
    END LOOP;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS idx_edges_active
    ON edges (src_type, src_id, dst_type, dst_id, rel)
    WHERE superseded_by IS NULL;

CREATE INDEX IF NOT EXISTS idx_edges_src_active
    ON edges (src_type, src_id) WHERE superseded_by IS NULL;
CREATE INDEX IF NOT EXISTS idx_edges_dst_active
    ON edges (dst_type, dst_id) WHERE superseded_by IS NULL;

CREATE OR REPLACE FUNCTION graph_node_exists(kind text, node_id uuid) RETURNS boolean
LANGUAGE plpgsql AS $$
BEGIN
    IF kind = 'person' THEN
        RETURN EXISTS (SELECT 1 FROM persons WHERE id = node_id AND merged_into IS NULL);
    ELSIF kind = 'org' THEN
        RETURN EXISTS (SELECT 1 FROM organizations WHERE id = node_id AND merged_into IS NULL);
    ELSIF kind = 'project' THEN
        RETURN EXISTS (SELECT 1 FROM projects WHERE id = node_id AND merged_into IS NULL);
    END IF;
    RETURN false;
END;
$$;

CREATE OR REPLACE FUNCTION edges_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'knowledge graph edges are append-only: DELETE is forbidden';
    END IF;

    IF TG_OP = 'UPDATE' THEN
        IF NEW.id IS DISTINCT FROM OLD.id
           OR NEW.src_type IS DISTINCT FROM OLD.src_type
           OR NEW.src_id IS DISTINCT FROM OLD.src_id
           OR NEW.dst_type IS DISTINCT FROM OLD.dst_type
           OR NEW.dst_id IS DISTINCT FROM OLD.dst_id
           OR NEW.rel IS DISTINCT FROM OLD.rel
           OR NEW.epistemic IS DISTINCT FROM OLD.epistemic
           OR NEW.confidence IS DISTINCT FROM OLD.confidence
           OR NEW.source_memory_id IS DISTINCT FROM OLD.source_memory_id
           OR NEW.source_episode_id IS DISTINCT FROM OLD.source_episode_id
           OR NEW.created_at IS DISTINCT FROM OLD.created_at
        THEN
            RAISE EXCEPTION 'edge identity columns are immutable';
        END IF;
        IF OLD.superseded_by IS NULL THEN
            IF NEW.superseded_by IS NULL THEN
                RAISE EXCEPTION 'edge update must retire the edge';
            END IF;
            IF NEW.superseded_by <> OLD.id
               AND NOT EXISTS (SELECT 1 FROM edges WHERE id = NEW.superseded_by) THEN
                RAISE EXCEPTION 'successor edge does not exist';
            END IF;
        ELSIF OLD.superseded_by = OLD.id THEN
            IF NEW.superseded_by = OLD.id
               OR NOT EXISTS (SELECT 1 FROM edges WHERE id = NEW.superseded_by) THEN
                RAISE EXCEPTION 'retired edge must point at its successor';
            END IF;
        ELSE
            RAISE EXCEPTION 'edge % is superseded; updates are forbidden', OLD.id;
        END IF;
        RETURN NEW;
    END IF;

    IF TG_OP = 'INSERT' THEN
        IF NEW.superseded_by IS NOT NULL THEN
            RAISE EXCEPTION 'a new edge cannot start superseded';
        END IF;
        IF NEW.epistemic NOT IN ('verified','stated','inferred') THEN
            RAISE EXCEPTION 'edge epistemic must be verified, stated, or inferred';
        END IF;
        IF NEW.src_type = NEW.dst_type AND NEW.src_id = NEW.dst_id THEN
            RAISE EXCEPTION 'edge cannot loop a node to itself';
        END IF;
        IF NOT (
            (NEW.rel = 'works_at' AND NEW.src_type = 'person' AND NEW.dst_type = 'org')
            OR (NEW.rel = 'leads' AND NEW.src_type = 'person' AND NEW.dst_type = 'project')
            OR (NEW.rel = 'member_of' AND NEW.src_type = 'person' AND NEW.dst_type IN ('org','project'))
            OR (NEW.rel = 'part_of' AND NEW.src_type = 'project' AND NEW.dst_type = 'org')
            OR (NEW.rel = 'knows' AND NEW.src_type = 'person' AND NEW.dst_type = 'person')
            OR (NEW.rel = 'introduced_by' AND NEW.src_type = 'person' AND NEW.dst_type = 'person')
        ) THEN
            RAISE EXCEPTION 'relation % is not allowed from % to %', NEW.rel, NEW.src_type, NEW.dst_type;
        END IF;
        IF NOT graph_node_exists(NEW.src_type, NEW.src_id) THEN
            RAISE EXCEPTION 'source % % does not exist', NEW.src_type, NEW.src_id;
        END IF;
        IF NOT graph_node_exists(NEW.dst_type, NEW.dst_id) THEN
            RAISE EXCEPTION 'destination % % does not exist', NEW.dst_type, NEW.dst_id;
        END IF;
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'unsupported edge operation %', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS edges_guard ON edges;
CREATE TRIGGER edges_guard
    BEFORE INSERT OR UPDATE OR DELETE ON edges
    FOR EACH ROW
    EXECUTE FUNCTION edges_guard();

CREATE OR REPLACE FUNCTION graph_nodes_no_delete() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% rows are not deleted; set merged_into instead', TG_TABLE_NAME;
END;
$$;

DROP TRIGGER IF EXISTS organizations_no_delete ON organizations;
CREATE TRIGGER organizations_no_delete
    BEFORE DELETE ON organizations
    FOR EACH ROW
    EXECUTE FUNCTION graph_nodes_no_delete();

DROP TRIGGER IF EXISTS projects_no_delete ON projects;
CREATE TRIGGER projects_no_delete
    BEFORE DELETE ON projects
    FOR EACH ROW
    EXECUTE FUNCTION graph_nodes_no_delete();

-- Schema v2 columns so organizations and projects can be rendered like other
-- CIRM entities. vault_created stays NULL until a source date exists.
ALTER TABLE organizations
    ADD COLUMN IF NOT EXISTS vault_type vault_type
        GENERATED ALWAYS AS ('entity') STORED,
    ADD COLUMN IF NOT EXISTS vault_status vault_status
        GENERATED ALWAYS AS (
            CASE WHEN merged_into IS NOT NULL THEN 'archived' ELSE 'active' END
        ) STORED,
    ADD COLUMN IF NOT EXISTS vault_domain vault_domain NOT NULL DEFAULT 'knowledge',
    ADD COLUMN IF NOT EXISTS vault_created DATE,
    ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';

ALTER TABLE projects
    ADD COLUMN IF NOT EXISTS vault_type vault_type
        GENERATED ALWAYS AS ('project-note') STORED,
    ADD COLUMN IF NOT EXISTS vault_status vault_status
        GENERATED ALWAYS AS (
            CASE
                WHEN merged_into IS NOT NULL OR status = 'closed' THEN 'archived'
                WHEN status = 'paused' THEN 'draft'
                ELSE 'active'
            END
        ) STORED,
    ADD COLUMN IF NOT EXISTS vault_domain vault_domain NOT NULL DEFAULT 'knowledge',
    ADD COLUMN IF NOT EXISTS vault_created DATE,
    ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';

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
    FROM vault_exports
    UNION ALL
    SELECT 'organization', id::text, vault_type, vault_created, vault_domain, vault_status, tags
    FROM organizations
    UNION ALL
    SELECT 'project', id::text, vault_type, vault_created, vault_domain, vault_status, tags
    FROM projects;
