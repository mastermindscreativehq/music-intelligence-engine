-- One-time OAuth sign-in handoff (mirror of SQLite schema v17).
--
-- The Google callback redirects the browser with a short-lived, single-use
-- code; the SPA redeems it with a POST. Codes are stored only as SHA-256
-- hashes, and the row holds the user, never a session token. Redemption is a
-- single DELETE ... RETURNING, so a code is consumed atomically and cannot be
-- replayed from any process or replica.

CREATE TABLE IF NOT EXISTS oauth_handoff (
    code_hash  TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oauth_handoff_expires ON oauth_handoff(expires_at);
