-- 009: deployment-neutral vault settings.
--
-- Domains are deployment-specific (CIRM_VAULT_DOMAINS), so the database checks
-- only that a domain is a lowercase slug; the application validates membership.
-- The report folder is configurable (CIRM_VAULT_REPORT_DIR), so the export path
-- check becomes a safe-relative-path check instead of a fixed prefix.
DO $$
DECLARE c RECORD;
BEGIN
    FOR c IN SELECT con.conname FROM pg_constraint con
             JOIN pg_type t ON t.oid = con.contypid
             WHERE t.typname = 'vault_domain' AND con.conname <> 'vault_domain_slug'
    LOOP
        EXECUTE format('ALTER DOMAIN vault_domain DROP CONSTRAINT %I', c.conname);
    END LOOP;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint con JOIN pg_type t ON t.oid = con.contypid
                   WHERE t.typname = 'vault_domain' AND con.conname = 'vault_domain_slug') THEN
        ALTER DOMAIN vault_domain ADD CONSTRAINT vault_domain_slug
            CHECK (VALUE ~ '^[a-z][a-z0-9-]{0,31}$');
    END IF;
END $$;

ALTER TABLE vault_exports DROP CONSTRAINT IF EXISTS vault_exports_report_path;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'vault_exports_safe_path') THEN
        ALTER TABLE vault_exports ADD CONSTRAINT vault_exports_safe_path
            CHECK (note_path ~ '^[^/\\][^\\]*\.md$' AND note_path NOT LIKE '%..%');
    END IF;
END $$;
