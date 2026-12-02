-- Similar cards (app/similar.py, docs/design.md §7): one vector per card text, whatever the card or note it comes from.
CREATE TABLE embeddings (
    text_hash TEXT NOT NULL,   -- SHA-256 of the text that was embedded
    model     TEXT NOT NULL,
    vector    BLOB NOT NULL,   -- float16, normalized
    PRIMARY KEY (text_hash, model)
) STRICT;

-- NULL: to compute (new or edited card).
ALTER TABLE card_drafts ADD COLUMN text_hash TEXT;
CREATE INDEX card_drafts_text_hash ON card_drafts (text_hash);

-- Text of the notes of the user's collection, read again after each sync (a cache: the collection is never written).
CREATE TABLE anki_notes (
    note_id   INTEGER PRIMARY KEY,
    guid      TEXT NOT NULL,
    mod       INTEGER NOT NULL,
    deck      TEXT NOT NULL,
    text      TEXT NOT NULL,
    text_hash TEXT NOT NULL
) STRICT;
CREATE INDEX anki_notes_text_hash ON anki_notes (text_hash);
