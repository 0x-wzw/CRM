-- Task 7: approval-gated writes + audit ledger.
-- Extends the existing approvals table (Notion page ID = approval token) with
-- gate lifecycle state and full before/after audit snapshots.

ALTER TABLE approvals
    ADD COLUMN IF NOT EXISTS request_id    TEXT,
    ADD COLUMN IF NOT EXISTS status        TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','approved','rejected','expired','error')),
    ADD COLUMN IF NOT EXISTS before_state  JSONB,
    ADD COLUMN IF NOT EXISTS after_state   JSONB,
    ADD COLUMN IF NOT EXISTS approved_by   TEXT,
    ADD COLUMN IF NOT EXISTS notion_url    TEXT,
    ADD COLUMN IF NOT EXISTS error_message TEXT,
    ADD COLUMN IF NOT EXISTS updated_at    TIMESTAMPTZ NOT NULL DEFAULT now();

-- One pending request per correlation id (idempotent tool retries).
CREATE UNIQUE INDEX IF NOT EXISTS idx_approvals_request_id
    ON approvals (request_id) WHERE request_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_approvals_token ON approvals (approval_token);
CREATE INDEX IF NOT EXISTS idx_approvals_created_at ON approvals (created_at DESC);
