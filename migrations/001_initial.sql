-- CRM schema v1: 9 tables. Raw ledger immutable; everything else derived & traceable.
CREATE EXTENSION IF NOT EXISTS vector;

-- 1. persons: one canonical identity
CREATE TABLE IF NOT EXISTS persons (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    display_name TEXT NOT NULL,
    org         TEXT,
    notes       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    merged_into UUID REFERENCES persons(id)  -- merge = point at canonical row, never delete
);

-- 2. handles: N channel identities -> one person
CREATE TABLE IF NOT EXISTS handles (
    id          BIGSERIAL PRIMARY KEY,
    person_id   UUID NOT NULL REFERENCES persons(id),
    channel     TEXT NOT NULL,               -- whatsapp|telegram|email|feishu|linkedin
    handle      TEXT NOT NULL,               -- raw handle (phone, email, username, jid)
    confidence  REAL NOT NULL DEFAULT 1.0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (channel, handle)
);
CREATE INDEX IF NOT EXISTS idx_handles_lookup ON handles (channel, handle);

-- 3. raw_messages: immutable ledger, append-only
CREATE TABLE IF NOT EXISTS raw_messages (
    id           BIGSERIAL PRIMARY KEY,
    channel      TEXT NOT NULL,
    thread_id    TEXT NOT NULL,
    reply_to     TEXT,                        -- channel-native reply key
    direction    TEXT NOT NULL CHECK (direction IN ('in','out')),
    sender_handle TEXT,
    content      TEXT NOT NULL,
    ts           TIMESTAMPTZ NOT NULL,        -- tz-normalized
    message_key  TEXT NOT NULL,               -- channel-native unique id (idempotency)
    ingested_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (channel, message_key)
);
CREATE INDEX IF NOT EXISTS idx_raw_thread ON raw_messages (thread_id, ts);

-- 4. episodes: reconstructed conversations spanning days/channels
CREATE TABLE IF NOT EXISTS episodes (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    participant_ids UUID[] NOT NULL,
    topic        TEXT,
    summary      TEXT,
    key_points   JSONB DEFAULT '[]',
    source_message_ids BIGINT[] NOT NULL DEFAULT '{}',  -- trace to raw
    started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at     TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 5. memories: relational facts w/ epistemic status + retention
CREATE TABLE IF NOT EXISTS memories (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    person_id     UUID REFERENCES persons(id),
    content       TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'relational',   -- relational|contextual|decision
    epistemic     TEXT NOT NULL DEFAULT 'inferred'
                  CHECK (epistemic IN ('verified','stated','inferred','temporary','expired')),
    retention_class TEXT NOT NULL DEFAULT 'casual'      -- casual(90d)|persistent|until_resolved
                  ,
    expires_at    TIMESTAMPTZ,
    source_message_ids BIGINT[] DEFAULT '{}',
    episode_id    UUID REFERENCES episodes(id),
    embedding     vector(1024),
    superseded_by UUID REFERENCES memories(id),          -- correction = supersede, never delete
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_memories_person ON memories (person_id, epistemic);

-- 6. commitments: action memory
CREATE TABLE IF NOT EXISTS commitments (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_person UUID REFERENCES persons(id),
    what         TEXT NOT NULL,
    direction    TEXT NOT NULL CHECK (direction IN ('they_owe','we_owe')),
    due_date     DATE,
    status       TEXT NOT NULL DEFAULT 'open'
                 CHECK (status IN ('open','done','cancelled','expired')),
    source_message_ids BIGINT[] DEFAULT '{}',
    episode_id   UUID REFERENCES episodes(id),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at  TIMESTAMPTZ
);

-- 7. edges: minimal graph person<->org<->project<->person
CREATE TABLE IF NOT EXISTS edges (
    id       BIGSERIAL PRIMARY KEY,
    src_type TEXT NOT NULL CHECK (src_type IN ('person','org','project')),
    src_id   UUID NOT NULL,
    dst_type TEXT NOT NULL CHECK (dst_type IN ('person','org','project')),
    dst_id   UUID NOT NULL,
    rel      TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (src_type, src_id, dst_type, dst_id, rel)
);

-- 8. approvals: write audit (Notion page id = approval token)
CREATE TABLE IF NOT EXISTS approvals (
    id            BIGSERIAL PRIMARY KEY,
    tool          TEXT NOT NULL,
    agent         TEXT NOT NULL,
    approval_token TEXT NOT NULL,               -- Notion page ID
    payload       JSONB NOT NULL,
    result        TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 9. sync_state: per-channel ingest cursor + canary
CREATE TABLE IF NOT EXISTS sync_state (
    channel     TEXT PRIMARY KEY,
    last_seen_key TEXT,
    last_ingest TIMESTAMPTZ,
    canary_at   TIMESTAMPTZ
);
