-- The order of the documents on the home page, chosen by the user (drag and drop): ascending. The documents keep the
-- order they had (the most recent first); a new one comes first (documents.create).
ALTER TABLE documents ADD COLUMN position INTEGER;
UPDATE documents SET position = -id;
