-- CIRM → vault promotion audit (v0.2.1)
-- One exported note per (person, content hash). Never stores note content.
CREATE TABLE IF NOT EXISTS vault_exports (
    id            BIGSERIAL PRIMARY KEY,
    person_id     UUID NOT NULL REFERENCES persons(id),
    note_path     TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    approval_token TEXT,
    exported_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (person_id, content_hash)
);
CREATE INDEX IF NOT EXISTS idx_vault_exports_person ON vault_exports (person_id, exported_at DESC);
