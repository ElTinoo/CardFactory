-- Laboratory (docs/design.md §7): profile drafts, test sets, trials (one variant, or A/B blind) and their ratings.

-- A draft: a full profile spec (and prompt version) to try without touching the profile until adopted.
CREATE TABLE profile_drafts (
    id            INTEGER PRIMARY KEY,
    profile_id    INTEGER REFERENCES profiles (id) ON DELETE SET NULL,
    label         TEXT NOT NULL,
    settings_json TEXT NOT NULL CHECK (json_valid(settings_json)),
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
) STRICT;

-- A test set: chunks chosen at random or by hand. Their text is copied, so the set survives
-- a re-chunking or the deletion of the document.
CREATE TABLE test_sets (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE,
    mode       TEXT NOT NULL CHECK (mode IN ('random', 'manual')),
    created_at INTEGER NOT NULL
) STRICT;

CREATE TABLE test_set_items (
    id           INTEGER PRIMARY KEY,
    test_set_id  INTEGER NOT NULL REFERENCES test_sets (id) ON DELETE CASCADE,
    position     INTEGER NOT NULL,
    document_id  INTEGER REFERENCES documents (id) ON DELETE SET NULL,
    chunk_id     INTEGER,  -- informative only: chunks are replaced by a re-chunking
    doc_title    TEXT NOT NULL,
    heading_path TEXT,
    page_start   INTEGER,
    page_end     INTEGER,
    text         TEXT NOT NULL,
    UNIQUE (test_set_id, position)
) STRICT;

-- A trial: a test set and one or two variants (a profile or a draft, frozen when the trial starts).
-- swap_json: for each item, whether variant 1 is shown first (blind order, drawn at random).
CREATE TABLE trials (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    test_set_id   INTEGER REFERENCES test_sets (id) ON DELETE SET NULL,
    variants_json TEXT NOT NULL CHECK (json_valid(variants_json)),
    swap_json     TEXT NOT NULL CHECK (json_valid(swap_json)),
    revealed      INTEGER NOT NULL DEFAULT 0 CHECK (revealed IN (0, 1)),
    created_at    INTEGER NOT NULL
) STRICT;

-- What a variant produced for an item (written by the result hook of the trial's jobs).
CREATE TABLE trial_outputs (
    trial_id     INTEGER NOT NULL REFERENCES trials (id) ON DELETE CASCADE,
    item_id      INTEGER NOT NULL REFERENCES test_set_items (id) ON DELETE CASCADE,
    variant      INTEGER NOT NULL CHECK (variant IN (0, 1)),
    cards_json   TEXT NOT NULL CHECK (json_valid(cards_json)),
    facts_json   TEXT CHECK (facts_json IS NULL OR json_valid(facts_json)),
    dropped_json TEXT CHECK (dropped_json IS NULL OR json_valid(dropped_json)),
    created_at   INTEGER NOT NULL,
    PRIMARY KEY (trial_id, item_id, variant)
) STRICT;

CREATE TABLE trial_ratings (
    trial_id INTEGER NOT NULL REFERENCES trials (id) ON DELETE CASCADE,
    item_id  INTEGER NOT NULL,
    variant  INTEGER NOT NULL CHECK (variant IN (0, 1)),
    card     INTEGER NOT NULL,
    rating   TEXT NOT NULL CHECK (rating IN ('keep', 'edit', 'reject')),
    PRIMARY KEY (trial_id, item_id, variant, card)
) STRICT;

CREATE TABLE trial_prefs (
    trial_id   INTEGER NOT NULL REFERENCES trials (id) ON DELETE CASCADE,
    item_id    INTEGER NOT NULL,
    preference TEXT CHECK (preference IS NULL OR preference IN ('0', '1', 'tie')),
    note       TEXT,
    PRIMARY KEY (trial_id, item_id)
) STRICT;

-- Jobs of a trial have no chunk: they carry the trial in their context.
CREATE INDEX jobs_trial ON jobs (json_extract(context_json, '$.trial.trial_id'));
