-- The preparation can change after the generation (docs/design.md §7): a chunk that no longer exists keeps its cards.
--   current:  part of the document's text;
--   retired:  gone from the text, current again if the same text comes back;
--   replaced: gone, and its cards not reviewed were deleted: never current again (the text would be generated anew).
-- Chunks that are not current have idx = -id (UNIQUE (document_id, idx)).
ALTER TABLE chunks ADD COLUMN state TEXT NOT NULL DEFAULT 'current' CHECK (state IN ('current', 'retired', 'replaced'));
