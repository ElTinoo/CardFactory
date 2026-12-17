-- Zones of interest circled while reading (docs/design.md §7, "The reader"): a zone of a page read by the model is now a
-- figure to describe (as before), a passage to keep alone ("keep": the page's text becomes the passages kept) or an
-- important passage (highlighted in the page's text). And where the reading of a document stopped, to go on from there.
ALTER TABLE page_zones ADD COLUMN kind TEXT NOT NULL DEFAULT 'figure' CHECK (kind IN ('figure', 'keep', 'important'));
ALTER TABLE documents ADD COLUMN reader_page INTEGER;
