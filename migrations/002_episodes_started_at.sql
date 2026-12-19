-- Patch: episodes.started_at NOT NULL DEFAULT now()
ALTER TABLE episodes ALTER COLUMN started_at SET DEFAULT now();
UPDATE episodes SET started_at = now() WHERE started_at IS NULL;
ALTER TABLE episodes ALTER COLUMN started_at SET NOT NULL;