-- Web UI sessions (single user in v0.1). Only a SHA-256 hash of the session
-- token is stored: a leaked database gives no usable session.
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL,
    -- min(created_at + max lifetime, last_seen + idle timeout)
    expires_at INTEGER NOT NULL,
    user_agent TEXT
) STRICT;

CREATE INDEX sessions_expiry ON sessions (expires_at);
