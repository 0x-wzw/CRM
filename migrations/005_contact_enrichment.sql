-- CIRM contact enrichment (v0.2.0)
-- Local staging of address-book records + approval-gated links into CIRM persons.
-- Staging is ingest (like raw_messages); linking/writes are NOT automatic.

CREATE TABLE IF NOT EXISTS contact_sources (
    id           BIGSERIAL PRIMARY KEY,
    source       TEXT NOT NULL CHECK (source IN ('google','macos')),
    external_id  TEXT NOT NULL,
    display_name TEXT NOT NULL,
    org          TEXT,
    title        TEXT,
    emails       JSONB NOT NULL DEFAULT '[]',
    phones       JSONB NOT NULL DEFAULT '[]',
    raw_hash     TEXT NOT NULL,
    imported_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source, external_id)
);
CREATE INDEX IF NOT EXISTS idx_contact_sources_source ON contact_sources (source);

CREATE TABLE IF NOT EXISTS contact_links (
    id            BIGSERIAL PRIMARY KEY,
    contact_id    BIGINT NOT NULL REFERENCES contact_sources(id),
    person_id     UUID NOT NULL REFERENCES persons(id),
    match_method  TEXT NOT NULL CHECK (match_method IN ('email','phone','name_org')),
    confidence    REAL NOT NULL DEFAULT 0.8,
    status        TEXT NOT NULL DEFAULT 'suggested'
                  CHECK (status IN ('suggested','approved','rejected')),
    approval_token TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (contact_id, person_id)
);
CREATE INDEX IF NOT EXISTS idx_contact_links_person ON contact_links (person_id, status);
