-- .apkg export (docs/design.md §8): when the card, as it is now, was last put in a file. Back to NULL when it changes.
ALTER TABLE card_drafts ADD COLUMN exported_at INTEGER;
