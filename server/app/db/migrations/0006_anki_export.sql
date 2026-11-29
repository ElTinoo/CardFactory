-- Insertion into Anki (docs/design.md §8).

-- Settings of this installation; "instance_id" goes into every note guid, so that two
-- installations (development and production) writing to one collection never collide.
CREATE TABLE app_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) STRICT;

ALTER TABLE card_drafts ADD COLUMN anki_note_id INTEGER;
CREATE INDEX card_drafts_anki_state ON card_drafts (anki_state);
