-- Add 'expired' to memories.epistemic check constraint
ALTER TABLE memories DROP CONSTRAINT IF EXISTS memories_epistemic_check;
ALTER TABLE memories ADD CONSTRAINT memories_epistemic_check
CHECK (epistemic IN ('verified','stated','inferred','temporary','expired'));