-- What a figure circled by the user is for (docs/design.md §7, "Figures on cards"): "learn", its description is part of
-- the passage and gives cards of its own (as before); "illustrate", it only illustrates the cards made from the text
-- around it, its description saying the model which ones. Its image goes under the answer either way.
ALTER TABLE page_zones ADD COLUMN purpose TEXT NOT NULL DEFAULT 'learn' CHECK (purpose IN ('learn', 'illustrate'));
