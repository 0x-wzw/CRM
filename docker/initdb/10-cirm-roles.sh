#!/bin/sh
# First-boot database setup for the standalone stack (runs once, as the
# Postgres superuser, only when the data volume is empty).
#
# Two login roles, so the application cannot weaken the approvals ledger:
#   crm_migrator  owns the schema and every object; used only by `migrate`.
#   crm_app       runtime role: data access only (SELECT/INSERT/UPDATE/DELETE),
#                 and on `approvals` just INSERT plus a column UPDATE list
#                 (migration 007). It cannot alter tables or disable triggers.
# The superuser password is used for nothing else after this script.
set -eu

: "${CIRM_MIGRATOR_PASSWORD:?CIRM_MIGRATOR_PASSWORD is required}"
: "${CIRM_APP_PASSWORD:?CIRM_APP_PASSWORD is required}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v migrator_pw="$CIRM_MIGRATOR_PASSWORD" -v app_pw="$CIRM_APP_PASSWORD" <<'SQL'
CREATE ROLE crm_migrator LOGIN PASSWORD :'migrator_pw';
CREATE ROLE crm_app LOGIN PASSWORD :'app_pw';

-- pgvector needs a superuser to install; migration 001 then finds it present.
CREATE EXTENSION IF NOT EXISTS vector;

SELECT format('ALTER DATABASE %I OWNER TO crm_migrator', current_database()) \gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database()) \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO crm_app', current_database()) \gexec

ALTER SCHEMA public OWNER TO crm_migrator;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO crm_app;

ALTER DEFAULT PRIVILEGES FOR ROLE crm_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO crm_app;
ALTER DEFAULT PRIVILEGES FOR ROLE crm_migrator IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO crm_app;
SQL

echo "cirm: roles crm_migrator and crm_app created"
