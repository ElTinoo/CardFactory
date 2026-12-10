-- A figure described after the cards were made (docs/design.md §7): the model proposes it to the cards of its page that
-- it illustrates; the user adds it under the answer or ignores it. Removed with the zone, and by any decision on the figure.
ALTER TABLE card_drafts ADD COLUMN suggested_zone_id INTEGER REFERENCES page_zones (id) ON DELETE SET NULL;
CREATE INDEX card_drafts_suggested_zone ON card_drafts (suggested_zone_id) WHERE suggested_zone_id IS NOT NULL;
