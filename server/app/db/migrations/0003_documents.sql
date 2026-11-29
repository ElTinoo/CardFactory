-- Document extraction (docs/design.md §7).
-- documents.status vocabulary lives in app/documents.py: uploaded, extracting, chunked, error.

ALTER TABLE documents ADD COLUMN title TEXT;
ALTER TABLE documents ADD COLUMN size_bytes INTEGER;
ALTER TABLE documents ADD COLUMN error TEXT;
-- Chunk size chosen for this document; NULL means CHUNK_TARGET_TOKENS.
ALTER TABLE documents ADD COLUMN chunk_target_tokens INTEGER CHECK (chunk_target_tokens IS NULL OR chunk_target_tokens > 0);

CREATE INDEX documents_status ON documents (status, id);

-- One row per page: what extraction found, and what still needs OCR (v0.2).
CREATE TABLE document_pages (
    document_id INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    page_no     INTEGER NOT NULL,
    char_count  INTEGER NOT NULL,
    image_count INTEGER NOT NULL,
    needs_ocr   INTEGER NOT NULL DEFAULT 0 CHECK (needs_ocr IN (0, 1)),
    excluded    TEXT CHECK (excluded IS NULL OR excluded IN ('toc', 'blank')),
    PRIMARY KEY (document_id, page_no)
) STRICT;
