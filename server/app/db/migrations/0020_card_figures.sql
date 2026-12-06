-- A card can show a figure the user described (a page zone), under its answer in Anki (docs/design.md §7).
-- figure_media_synced: its image has reached the user's media folder (like occlusions.media_synced).
ALTER TABLE card_drafts ADD COLUMN zone_id INTEGER REFERENCES page_zones (id) ON DELETE SET NULL;
ALTER TABLE card_drafts ADD COLUMN figure_media_synced INTEGER NOT NULL DEFAULT 0 CHECK (figure_media_synced IN (0, 1));
CREATE INDEX card_drafts_zone ON card_drafts (zone_id) WHERE zone_id IS NOT NULL;
