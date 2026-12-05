CREATE TABLE IF NOT EXISTS helius_event_inbox (
    id BIGSERIAL PRIMARY KEY,
    signature TEXT NOT NULL UNIQUE,
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','processing','processed','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_error TEXT,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS helius_inbox_ready_idx
    ON helius_event_inbox(status, next_attempt_at, received_at)
    WHERE status IN ('pending','failed');
CREATE INDEX IF NOT EXISTS helius_inbox_stale_idx
    ON helius_event_inbox(updated_at)
    WHERE status='processing';
