CREATE TABLE IF NOT EXISTS buy_alert_deliveries (
    signature TEXT NOT NULL,
    chat_id BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    sent_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(signature, chat_id)
);
CREATE INDEX IF NOT EXISTS buy_alert_retry_idx ON buy_alert_deliveries(status, created_at);
