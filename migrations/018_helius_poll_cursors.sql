CREATE TABLE IF NOT EXISTS helius_poll_cursors (
    mint TEXT PRIMARY KEY,
    last_signature TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS helius_poll_cursors_updated_idx
    ON helius_poll_cursors(updated_at);
