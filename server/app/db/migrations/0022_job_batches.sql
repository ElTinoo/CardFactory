-- The queue as the user sees it (docs/design.md §7): a job's batch is the launch it belongs to (a document's
-- generation or reading, a Laboratory trial), named by its first job; a later stage of that launch (the cards of a
-- two-pass generation) stays in it. The worker takes the oldest batch first, so a document is processed as a block.
-- started_at: when the job was last leased or the worker started on it; with finished_at, it measures how long a job
-- takes, for the time remaining.
ALTER TABLE jobs ADD COLUMN batch INTEGER;
ALTER TABLE jobs ADD COLUMN started_at INTEGER;
UPDATE jobs SET batch = id;
CREATE INDEX jobs_batch ON jobs (batch);
