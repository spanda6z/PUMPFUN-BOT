ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS payment_checked_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS orders_payment_checked_idx
    ON orders(payment_checked_at,expires_at)
    WHERE status IN ('awaiting_payment','underpaid','expired','paid','overpaid','late_payment_review');
