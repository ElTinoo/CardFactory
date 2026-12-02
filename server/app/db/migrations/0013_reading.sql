-- Pages read by the vision model (docs/design.md §7): the text, corrected then validated by the user, replaces
-- the page's own text layer at the next chunking.
CREATE TABLE page_texts (
    document_id    INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    page_no        INTEGER NOT NULL CHECK (page_no >= 1),
    text           TEXT NOT NULL,  -- Markdown
    validated      INTEGER NOT NULL DEFAULT 0 CHECK (validated IN (0, 1)),
    edited         INTEGER NOT NULL DEFAULT 0 CHECK (edited IN (0, 1)),
    model          TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    updated_at     INTEGER NOT NULL,
    PRIMARY KEY (document_id, page_no)
) STRICT;

-- `ocr` jobs belong to a page, not to a chunk.
ALTER TABLE jobs ADD COLUMN document_id INTEGER REFERENCES documents (id) ON DELETE CASCADE;
ALTER TABLE jobs ADD COLUMN page_no INTEGER;
CREATE INDEX jobs_page ON jobs (document_id, page_no) WHERE document_id IS NOT NULL;

-- A name given by the user survives a new chunking.
ALTER TABLE documents ADD COLUMN title_custom INTEGER NOT NULL DEFAULT 0 CHECK (title_custom IN (0, 1));
