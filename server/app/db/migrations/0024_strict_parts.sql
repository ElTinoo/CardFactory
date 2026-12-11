-- Independent parts (docs/design.md §5, app/parts.py): every part a strict border of the chunks, so that a part can be
-- prepared or generated while another one is being generated. New documents get it at upload; here, the documents
-- without any card nor generation get it too, and are chunked again (a few seconds each). Those with cards keep their
-- chunks; the user switches them over in the "Parties" view.
UPDATE documents
SET prep_rules_json = json_set(COALESCE(prep_rules_json, '{"pages": {}, "zones": []}'), '$.strict_parts', json('true')),
    status = CASE WHEN status = 'chunked' THEN 'uploaded' ELSE status END
WHERE status IN ('uploaded', 'chunked', 'error')
  AND NOT EXISTS (SELECT 1 FROM chunks c JOIN card_drafts d ON d.chunk_id = c.id WHERE c.document_id = documents.id)
  AND NOT EXISTS (SELECT 1 FROM chunks c JOIN jobs j ON j.chunk_id = c.id WHERE c.document_id = documents.id);
