-- GPU state reported by the worker (docs/design.md §6): which check ran, on which card, and why the card
-- is busy, so the UI can say "GPU utilisé par : steam" instead of a bare "busy".
ALTER TABLE worker_status ADD COLUMN gpu_vendor TEXT;
ALTER TABLE worker_status ADD COLUMN gpu_card TEXT;
ALTER TABLE worker_status ADD COLUMN gpu_reason TEXT;
