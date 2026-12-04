ALTER TABLE groups
    ADD COLUMN IF NOT EXISTS max_alerts_per_minute INTEGER NOT NULL DEFAULT 20;

CREATE TABLE IF NOT EXISTS alert_rate_events (
    signature TEXT NOT NULL,
    chat_id BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(signature, chat_id)
);
CREATE INDEX IF NOT EXISTS alert_rate_events_chat_time_idx
    ON alert_rate_events(chat_id, created_at DESC);
