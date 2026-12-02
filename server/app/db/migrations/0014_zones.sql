-- Figures: zones drawn by the user on a page and described by the vision model (docs/design.md §7). A validated
-- description is added to the page's text, without replacing anything. `text` is NULL until the model answered.
CREATE TABLE page_zones (
    id             INTEGER PRIMARY KEY,
    document_id    INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    page_no        INTEGER NOT NULL CHECK (page_no >= 1),
    x0 REAL NOT NULL, y0 REAL NOT NULL, x1 REAL NOT NULL, y1 REAL NOT NULL,  -- PDF points
    text           TEXT,  -- Markdown
    validated      INTEGER NOT NULL DEFAULT 0 CHECK (validated IN (0, 1)),
    edited         INTEGER NOT NULL DEFAULT 0 CHECK (edited IN (0, 1)),
    model          TEXT,
    prompt_version TEXT,
    updated_at     INTEGER NOT NULL,
    CHECK (x1 > x0 AND y1 > y0),
    CHECK (validated = 0 OR text IS NOT NULL)
) STRICT;
CREATE INDEX page_zones_document ON page_zones (document_id, page_no);

ALTER TABLE jobs ADD COLUMN zone_id INTEGER REFERENCES page_zones (id) ON DELETE CASCADE;
CREATE INDEX jobs_zone ON jobs (zone_id) WHERE zone_id IS NOT NULL;
