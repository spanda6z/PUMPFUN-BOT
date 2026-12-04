ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS notification_claimed_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS orders_notification_claim_idx
    ON orders(notification_claimed_at,created_at)
    WHERE status <> notified_status;
