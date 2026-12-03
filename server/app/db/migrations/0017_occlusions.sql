-- Figures whose labels are hidden (app/occlusion.py, docs/design.md §7): one Image Occlusion note each, one card per mask.
-- They depend on the page only, not on the chunks: a photo without any text can have some, a document already generated too.
CREATE TABLE occlusions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,  -- in the note's guid: an id is never given again
    document_id    INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    page_no        INTEGER NOT NULL CHECK (page_no >= 1),
    x0 REAL NOT NULL, y0 REAL NOT NULL, x1 REAL NOT NULL, y1 REAL NOT NULL,  -- PDF points
    title          TEXT NOT NULL DEFAULT '',
    masks_json     TEXT CHECK (masks_json IS NULL OR json_valid(masks_json)),  -- [{label, x0, y0, x1, y1}], 0 to 1 of the
                                                                              -- figure; NULL until the model answered
    hide_all       INTEGER NOT NULL DEFAULT 1 CHECK (hide_all IN (0, 1)),
    validated      INTEGER NOT NULL DEFAULT 0 CHECK (validated IN (0, 1)),
    model          TEXT,
    prompt_version TEXT,
    anki_guid      TEXT UNIQUE,
    anki_note_id   INTEGER,
    anki_state     TEXT NOT NULL DEFAULT 'none' CHECK (anki_state IN ('none', 'added_local', 'synced')),
    media_synced   INTEGER NOT NULL DEFAULT 0 CHECK (media_synced IN (0, 1)),  -- the image reached the sync server
    exported_at    INTEGER,
    updated_at     INTEGER NOT NULL,
    CHECK (x1 > x0 AND y1 > y0),
    CHECK (validated = 0 OR masks_json IS NOT NULL)
) STRICT;
CREATE INDEX occlusions_document ON occlusions (document_id, page_no);

ALTER TABLE jobs ADD COLUMN occlusion_id INTEGER REFERENCES occlusions (id) ON DELETE CASCADE;
CREATE INDEX jobs_occlusion ON jobs (occlusion_id) WHERE occlusion_id IS NOT NULL;
