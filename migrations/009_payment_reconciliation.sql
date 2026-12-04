ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS paid_lamports BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS confirmed_at TIMESTAMPTZ;

ALTER TABLE payments
    ADD COLUMN IF NOT EXISTS confirmations INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS block_time BIGINT,
    ADD COLUMN IF NOT EXISTS observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE INDEX IF NOT EXISTS orders_payment_scan_idx
    ON orders(status, expires_at)
    WHERE status IN ('awaiting_payment','underpaid','expired');

CREATE INDEX IF NOT EXISTS payments_order_idx
    ON payments(order_id, observed_at DESC);

CREATE INDEX IF NOT EXISTS promotions_tier_queue_idx
    ON promotions(tier,status,created_at);
