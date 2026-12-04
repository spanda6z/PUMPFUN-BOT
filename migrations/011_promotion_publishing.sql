ALTER TABLE promotions
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ADD COLUMN IF NOT EXISTS last_error TEXT;

CREATE INDEX IF NOT EXISTS promotions_queue_idx
    ON promotions(tier,created_at)
    WHERE status='queued';
CREATE INDEX IF NOT EXISTS promotions_stale_publish_idx
    ON promotions(updated_at)
    WHERE status='publishing';
