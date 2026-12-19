-- Approval ledger integrity (v0.3.0).
--
-- The app may insert a pending row and move it once into a terminal state.
-- It cannot delete a row, rewrite the request payload, or leave a terminal
-- state. Payload and precondition hashes bind the approved action to the
-- submit-time snapshot; Notion properties are not the source of truth.
--
-- Triggers fire for the table owner as well. A table owner can still disable
-- triggers, so production should keep ownership with a migrator role and grant
-- crm_app only INSERT plus the column UPDATE list below. This migration
-- applies those grants when crm_app exists and does not own the table.
--
-- Rotate any database password that was previously committed (do not rewrite
-- git history). Then apply this file with scripts/migrate.py.
--
-- Suggested one-time lockdown (run as a superuser, then point CRM_DB_URL at
-- crm_app):
--   CREATE ROLE crm_migrator NOINHERIT LOGIN PASSWORD '<rotating-secret>';
--   ALTER TABLE approvals OWNER TO crm_migrator;
--   ALTER FUNCTION approvals_guard() OWNER TO crm_migrator;
--   ALTER FUNCTION approvals_block_truncate() OWNER TO crm_migrator;

ALTER TABLE approvals
    ADD COLUMN IF NOT EXISTS payload_hash      TEXT,
    ADD COLUMN IF NOT EXISTS precondition_hash TEXT;

CREATE OR REPLACE FUNCTION approvals_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'approvals ledger is append-only: DELETE is forbidden';
    END IF;

    IF TG_OP = 'INSERT' THEN
        IF NEW.status IS DISTINCT FROM 'pending' THEN
            RAISE EXCEPTION 'approvals insert must start pending (got %)', NEW.status;
        END IF;
        IF NEW.request_id IS NULL OR length(btrim(NEW.request_id)) = 0 THEN
            RAISE EXCEPTION 'approvals insert requires request_id';
        END IF;
        IF NEW.payload_hash IS NULL OR length(btrim(NEW.payload_hash)) = 0
           OR NEW.precondition_hash IS NULL OR length(btrim(NEW.precondition_hash)) = 0 THEN
            RAISE EXCEPTION 'approvals insert requires payload_hash and precondition_hash';
        END IF;
        IF NEW.approved_by IS NOT NULL OR NEW.after_state IS NOT NULL THEN
            RAISE EXCEPTION 'approvals insert cannot pre-seed approver or after_state';
        END IF;
        RETURN NEW;
    END IF;

    IF TG_OP = 'UPDATE' THEN
        IF OLD.status IS DISTINCT FROM 'pending' THEN
            RAISE EXCEPTION 'approvals row % is terminal (%); updates are forbidden',
                OLD.request_id, OLD.status;
        END IF;
        IF NEW.request_id IS DISTINCT FROM OLD.request_id
           OR NEW.tool IS DISTINCT FROM OLD.tool
           OR NEW.agent IS DISTINCT FROM OLD.agent
           OR NEW.approval_token IS DISTINCT FROM OLD.approval_token
           OR NEW.payload IS DISTINCT FROM OLD.payload
           OR NEW.before_state IS DISTINCT FROM OLD.before_state
           OR NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
           OR NEW.precondition_hash IS DISTINCT FROM OLD.precondition_hash
           OR NEW.notion_url IS DISTINCT FROM OLD.notion_url
           OR NEW.created_at IS DISTINCT FROM OLD.created_at
           OR NEW.id IS DISTINCT FROM OLD.id
        THEN
            RAISE EXCEPTION 'approvals identity/payload columns are immutable';
        END IF;
        IF NEW.status NOT IN ('approved', 'rejected', 'error', 'expired') THEN
            RAISE EXCEPTION 'illegal approvals transition pending -> %', NEW.status;
        END IF;
        IF NEW.status = 'approved' AND (NEW.approved_by IS NULL OR length(btrim(NEW.approved_by)) = 0) THEN
            RAISE EXCEPTION 'approved ledger row requires approved_by';
        END IF;
        IF NEW.status = 'approved' AND (OLD.payload_hash IS NULL OR OLD.precondition_hash IS NULL) THEN
            RAISE EXCEPTION 'approved transition requires payload_hash and precondition_hash';
        END IF;
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'unsupported approvals operation %', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS approvals_guard ON approvals;
CREATE TRIGGER approvals_guard
    BEFORE INSERT OR UPDATE OR DELETE ON approvals
    FOR EACH ROW
    EXECUTE FUNCTION approvals_guard();

CREATE OR REPLACE FUNCTION approvals_block_truncate() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    owner name;
    is_super boolean;
BEGIN
    SELECT tableowner INTO owner
    FROM pg_tables
    WHERE schemaname = current_schema() AND tablename = 'approvals';
    SELECT rolsuper INTO is_super FROM pg_roles WHERE rolname = current_user;
    IF current_user = owner OR COALESCE(is_super, false) THEN
        RETURN NULL;
    END IF;
    RAISE EXCEPTION 'approvals ledger is append-only: TRUNCATE is forbidden';
END;
$$;

DROP TRIGGER IF EXISTS approvals_no_truncate ON approvals;
CREATE TRIGGER approvals_no_truncate
    BEFORE TRUNCATE ON approvals
    FOR EACH STATEMENT
    EXECUTE FUNCTION approvals_block_truncate();

REVOKE DELETE, TRUNCATE, UPDATE ON TABLE approvals FROM PUBLIC;

DO $$
DECLARE
    owner name;
BEGIN
    SELECT tableowner INTO owner
    FROM pg_tables
    WHERE schemaname = 'public' AND tablename = 'approvals';
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crm_app')
       AND owner IS DISTINCT FROM 'crm_app' THEN
        EXECUTE 'REVOKE ALL ON TABLE approvals FROM crm_app';
        EXECUTE 'GRANT SELECT, INSERT ON TABLE approvals TO crm_app';
        EXECUTE 'GRANT UPDATE (status, result, after_state, approved_by, error_message, updated_at) ON TABLE approvals TO crm_app';
        EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE approvals_id_seq TO crm_app';
    ELSE
        RAISE NOTICE 'approvals owner is %; row triggers enforce the ledger. Reassign ownership to a migrator role so crm_app cannot disable triggers.', owner;
    END IF;
END $$;
