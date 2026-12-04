DROP INDEX IF EXISTS orders_payment_scan_idx;
CREATE INDEX IF NOT EXISTS orders_payment_scan_idx
    ON orders(status, expires_at)
    WHERE status IN ('awaiting_payment','underpaid','expired','paid','overpaid','late_payment_review');
