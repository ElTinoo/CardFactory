-- Purge of the original PDFs (docs/design.md §9): the file goes, chunks and cards stay.
ALTER TABLE documents ADD COLUMN purged_at INTEGER;
