ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ADD COLUMN IF NOT EXISTS notified_status TEXT NOT NULL DEFAULT 'awaiting_payment';

CREATE INDEX IF NOT EXISTS orders_notification_idx
    ON orders(user_id,updated_at DESC)
    WHERE status <> notified_status;
