-- Contextual layer (v0.8.0).
--
-- Two derived indexes connect the conversation ledger to the knowledge graph:
--
--   entity_mentions  which conversations touch which graph entities
--                    (persons via participation or name mention, orgs/projects
--                    via name mention). Evidence for every inferred link.
--   link_candidates  hidden links the deterministic inference engine found in
--                    the conversations but that are NOT yet graph edges.
--                    Never auto-applied: a human accepts via the existing
--                    approval-gated assert_edge / merge_persons flow.
--
-- Semantic relevance reuses the vector(1024) columns sketched in 001:
-- episodes and persons get deterministic hashed-lexical embeddings so
-- co-topic links can be found without any API spend.

ALTER TABLE episodes
    ADD COLUMN IF NOT EXISTS embedding vector(1024);
ALTER TABLE persons
    ADD COLUMN IF NOT EXISTS embedding vector(1024);

CREATE TABLE IF NOT EXISTS entity_mentions (
    id          BIGSERIAL PRIMARY KEY,
    episode_id  UUID REFERENCES episodes(id),
    message_id  BIGINT REFERENCES raw_messages(id),
    entity_type TEXT NOT NULL CHECK (entity_type IN ('person','org','project')),
    entity_id   UUID NOT NULL,
    surface     TEXT,                          -- how it appeared: participant | name | handle
    channel     TEXT NOT NULL,                 -- channel of the source message
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (message_id, entity_type, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_mentions_entity
    ON entity_mentions (entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_mentions_episode
    ON entity_mentions (episode_id);

CREATE TABLE IF NOT EXISTS concept_mentions (
    id            BIGSERIAL PRIMARY KEY,
    episode_id    UUID REFERENCES episodes(id),
    message_id    BIGINT REFERENCES raw_messages(id),
    label         TEXT NOT NULL,               -- canonical type label (ontology-shadow taxonomy)
    matched_alias TEXT NOT NULL,               -- the surface that matched (prefLabel or altLabel)
    channel       TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (message_id, label, matched_alias)
);
CREATE INDEX IF NOT EXISTS idx_concept_mentions_label
    ON concept_mentions (label);
CREATE INDEX IF NOT EXISTS idx_concept_mentions_episode
    ON concept_mentions (episode_id);

CREATE TABLE IF NOT EXISTS link_candidates (
    id               BIGSERIAL PRIMARY KEY,
    src_type         TEXT NOT NULL CHECK (src_type IN ('person','org','project')),
    src_id           UUID NOT NULL,
    dst_type         TEXT NOT NULL CHECK (dst_type IN ('person','org','project')),
    dst_id           UUID NOT NULL,
    rel              TEXT NOT NULL
                     CHECK (rel IN ('works_at','leads','member_of','part_of',
                                    'knows','introduced_by','merge_person')),
    score            REAL NOT NULL CHECK (score >= 0 AND score <= 1),
    rationale        TEXT NOT NULL,             -- deterministic evidence summary, no raw message text
    evidence         JSONB NOT NULL DEFAULT '{}',  -- {episode_ids, message_ids, channels, counts}
    status           TEXT NOT NULL DEFAULT 'open'
                     CHECK (status IN ('open','submitted','accepted','dismissed')),
    request_id       TEXT,                      -- approval request when submitted
    resolved_edge_id BIGINT,                    -- set on acceptance (merge_person leaves NULL)
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (src_type, src_id, dst_type, dst_id, rel)
);
CREATE INDEX IF NOT EXISTS idx_candidates_status
    ON link_candidates (status, score DESC);
CREATE INDEX IF NOT EXISTS idx_candidates_src
    ON link_candidates (src_type, src_id);
CREATE INDEX IF NOT EXISTS idx_candidates_dst
    ON link_candidates (dst_type, dst_id);

CREATE OR REPLACE FUNCTION candidates_no_delete() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'link_candidates rows are not deleted; dismiss them instead';
END;
$$;

DROP TRIGGER IF EXISTS link_candidates_no_delete ON link_candidates;
CREATE TRIGGER link_candidates_no_delete
    BEFORE DELETE ON link_candidates
    FOR EACH ROW
    EXECUTE FUNCTION candidates_no_delete();
