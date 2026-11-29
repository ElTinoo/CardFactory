-- v0.1 schema (docs/design.md §5).
-- Timestamps are INTEGER Unix seconds (UTC). JSON columns are TEXT checked with json_valid().

CREATE TABLE profiles (
    id                 INTEGER PRIMARY KEY,
    name               TEXT NOT NULL UNIQUE,
    deck               TEXT NOT NULL,
    allowed_note_types TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(allowed_note_types)),
    prompt_template    TEXT NOT NULL,
    examples_json      TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(examples_json))
) STRICT;

-- documents.status follows the lifecycle of §3; its vocabulary is defined in
-- the code (it is still expected to evolve), not frozen by a CHECK here.
CREATE TABLE documents (
    id          INTEGER PRIMARY KEY,
    filename    TEXT NOT NULL,
    sha256      TEXT NOT NULL UNIQUE,
    pages       INTEGER,
    status      TEXT NOT NULL DEFAULT 'uploaded',
    profile_id  INTEGER REFERENCES profiles (id),
    deck        TEXT,
    created_at  INTEGER NOT NULL,
    purge_after INTEGER
) STRICT;

CREATE TABLE chunks (
    id           INTEGER PRIMARY KEY,
    document_id  INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    idx          INTEGER NOT NULL,
    page_start   INTEGER,
    page_end     INTEGER,
    heading_path TEXT,
    text         TEXT NOT NULL,
    UNIQUE (document_id, idx)
) STRICT;

CREATE TABLE jobs (
    id           INTEGER PRIMARY KEY,
    kind         TEXT NOT NULL CHECK (kind IN ('generate', 'ocr', 'embed')),
    model        TEXT NOT NULL,
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'leased', 'done', 'failed')),
    lease_until  INTEGER,
    attempts     INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    result_json  TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
    error        TEXT,
    created_at   INTEGER NOT NULL,
    finished_at  INTEGER,
    -- A leased job always has an expiry; other states never do.
    CHECK ((status = 'leased') = (lease_until IS NOT NULL))
) STRICT;

CREATE INDEX jobs_queue ON jobs (status, kind, model, id);

CREATE TABLE card_drafts (
    id             INTEGER PRIMARY KEY,
    chunk_id       INTEGER NOT NULL REFERENCES chunks (id),
    job_id         INTEGER REFERENCES jobs (id),
    note_type      TEXT NOT NULL,
    fields_json    TEXT NOT NULL CHECK (json_valid(fields_json)),
    tags           TEXT NOT NULL DEFAULT '',
    source_excerpt TEXT,
    importance     INTEGER,
    status         TEXT NOT NULL DEFAULT 'to_review'
                   CHECK (status IN ('to_review', 'accepted', 'edited', 'rejected')),
    anki_guid      TEXT UNIQUE,
    anki_state     TEXT NOT NULL DEFAULT 'none'
                   CHECK (anki_state IN ('none', 'added_local', 'synced')),
    reviewed_at    INTEGER
) STRICT;

CREATE INDEX card_drafts_chunk ON card_drafts (chunk_id);
CREATE INDEX card_drafts_status ON card_drafts (status);

CREATE TABLE worker_status (
    worker_id   TEXT PRIMARY KEY,
    last_seen   INTEGER NOT NULL,
    version     TEXT,
    gpu_free    INTEGER CHECK (gpu_free IS NULL OR gpu_free IN (0, 1)),
    models_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(models_json))
) STRICT;
