-- Lessons (docs/design.md §7): corrections and rejections the user chose to show to the model, for one profile, as
-- before/after pairs. The cards are copied: a lesson outlives its card.
CREATE TABLE lessons (
    id          INTEGER PRIMARY KEY,
    profile_id  INTEGER NOT NULL REFERENCES profiles (id) ON DELETE CASCADE,
    draft_id    INTEGER REFERENCES card_drafts (id) ON DELETE SET NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('edit', 'reject')),
    note_type   TEXT NOT NULL,
    before_json TEXT NOT NULL CHECK (json_valid(before_json)),  -- the card as the model wrote it
    after_json  TEXT CHECK (after_json IS NULL OR json_valid(after_json)),  -- as the user corrected it
    reason      TEXT NOT NULL DEFAULT '' CHECK (length(reason) <= 300),
    active      INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at  INTEGER NOT NULL,
    CHECK ((kind = 'edit') = (after_json IS NOT NULL))
) STRICT;
CREATE INDEX lessons_profile ON lessons (profile_id, active, created_at);
CREATE UNIQUE INDEX lessons_draft ON lessons (draft_id) WHERE draft_id IS NOT NULL;
