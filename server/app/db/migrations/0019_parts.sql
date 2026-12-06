-- Parts of a document (docs/design.md §7): from the level-1 headings and the user's cuts. Each can be reviewed and
-- generated again on its own, and be a sub-deck in Anki.
ALTER TABLE chunks ADD COLUMN part_no INTEGER NOT NULL DEFAULT 0 CHECK (part_no >= 0);
ALTER TABLE chunks ADD COLUMN part TEXT NOT NULL DEFAULT '';
ALTER TABLE documents ADD COLUMN subdecks INTEGER NOT NULL DEFAULT 0 CHECK (subdecks IN (0, 1));

-- Documents chunked before: the first heading of each chunk, until the next chunking (which gives the same chunks).
UPDATE chunks SET part = trim(CASE WHEN instr(heading_path, ' › ') > 0 THEN substr(heading_path, 1, instr(heading_path, ' › ') - 1)
                                   ELSE coalesce(heading_path, '') END);
UPDATE chunks SET part = trim(substr(part, 1, instr(part, ' ; ') - 1)) WHERE instr(part, ' ; ') > 0;
UPDATE chunks SET part = substr(part, 1, 100);
UPDATE chunks SET part_no = (
    SELECT COUNT(DISTINCT c2.part) FROM chunks c2 WHERE c2.document_id = chunks.document_id AND c2.state = 'current'
    AND c2.idx < (SELECT MIN(c3.idx) FROM chunks c3 WHERE c3.document_id = chunks.document_id AND c3.state = 'current'
                  AND c3.part = chunks.part))
WHERE state = 'current';
