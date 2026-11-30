-- Settings changed from the UI (docs/design.md §10): overrides of the environment defaults, for a whitelist of keys
-- (app/runtime_settings.py). Secrets and deployment paths are never stored here.
CREATE TABLE settings (
    key        TEXT PRIMARY KEY,
    value_json TEXT NOT NULL CHECK (json_valid(value_json)),
    updated_at INTEGER NOT NULL
) STRICT;

-- What the worker runs with, and which of its settings its own machine pins (worker.env wins over the UI).
ALTER TABLE worker_status ADD COLUMN config_json TEXT CHECK (config_json IS NULL OR json_valid(config_json));
