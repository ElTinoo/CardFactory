-- The journal of the tasks (docs/design.md §6): what happened to each job, attempt by attempt. A job only keeps its last
-- error; this keeps why each attempt was asked again. Measures and reasons only, never a document's text nor an answer.
-- Kept 30 days (app/maintenance.py).
CREATE TABLE job_events (
    id        INTEGER PRIMARY KEY,
    job_id    INTEGER NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    attempt   INTEGER NOT NULL,
    at        INTEGER NOT NULL,
    event     TEXT NOT NULL
              CHECK (event IN ('leased', 'loading', 'running', 'answer', 'done', 'retry', 'failed', 'stopped')),
    detail    TEXT,
    data_json TEXT CHECK (data_json IS NULL OR json_valid(data_json))
) STRICT;
CREATE INDEX job_events_job ON job_events (job_id, id);
CREATE INDEX job_events_at ON job_events (at);
