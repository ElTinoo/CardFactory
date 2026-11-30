-- Preparation of a document before generation (docs/design.md §7): the user's rules (pages excluded or forced in,
-- zones excluded, kept or restored), applied by the extraction. Pages can now be excluded by the user.
ALTER TABLE documents ADD COLUMN prep_rules_json TEXT CHECK (prep_rules_json IS NULL OR json_valid(prep_rules_json));

-- SQLite cannot change a CHECK constraint: rebuild document_pages with "user" as an exclusion reason.
CREATE TABLE document_pages_new (
    document_id INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    page_no     INTEGER NOT NULL,
    char_count  INTEGER NOT NULL,
    image_count INTEGER NOT NULL,
    needs_ocr   INTEGER NOT NULL DEFAULT 0 CHECK (needs_ocr IN (0, 1)),
    excluded    TEXT CHECK (excluded IS NULL OR excluded IN ('toc', 'blank', 'user')),
    PRIMARY KEY (document_id, page_no)
) STRICT;
INSERT INTO document_pages_new SELECT document_id, page_no, char_count, image_count, needs_ocr, excluded FROM document_pages;
DROP TABLE document_pages;
ALTER TABLE document_pages_new RENAME TO document_pages;
