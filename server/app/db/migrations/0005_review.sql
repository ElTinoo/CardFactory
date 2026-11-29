-- Review (docs/design.md §7): the fields as generated, kept when the user edits a card.
-- Material for later: examples from edited cards (v0.3), and what gets corrected most often.
ALTER TABLE card_drafts ADD COLUMN original_fields_json TEXT
    CHECK (original_fields_json IS NULL OR json_valid(original_fields_json));

CREATE INDEX card_drafts_review ON card_drafts (chunk_id, status);
