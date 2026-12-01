-- Profiles edited in the UI (docs/design.md §7): origin "file" (profiles/*.yaml, reloaded at startup) or "ui"
-- (created or modified in the UI: never overwritten by the reload).
ALTER TABLE profiles ADD COLUMN origin TEXT NOT NULL DEFAULT 'file' CHECK (origin IN ('file', 'ui'));
ALTER TABLE profiles ADD COLUMN updated_at INTEGER;
