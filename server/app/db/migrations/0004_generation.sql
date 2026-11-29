-- Card generation (docs/design.md §7).

-- A generation job belongs to a chunk; context_json keeps what is needed to process
-- its result (strategy, stage, profile, note types, facts of a first pass…).
ALTER TABLE jobs ADD COLUMN chunk_id INTEGER REFERENCES chunks (id);
ALTER TABLE jobs ADD COLUMN context_json TEXT CHECK (context_json IS NULL OR json_valid(context_json));
CREATE INDEX jobs_chunk ON jobs (chunk_id);

-- The complete validated profile (profiles/*.yaml).
ALTER TABLE profiles ADD COLUMN settings_json TEXT CHECK (settings_json IS NULL OR json_valid(settings_json));

-- Whether the quoted source excerpt was found in the chunk (a hint of hallucination when not).
ALTER TABLE card_drafts ADD COLUMN excerpt_found INTEGER CHECK (excerpt_found IS NULL OR excerpt_found IN (0, 1));
