CREATE TABLE IF NOT EXISTS refunds (
    signature TEXT PRIMARY KEY,
    order_id UUID NOT NULL REFERENCES orders(id),
    recipient TEXT NOT NULL,
    lamports BIGINT NOT NULL CHECK (lamports > 0),
    status TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed')),
    block_time BIGINT,
    created_by BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS refunds_order_idx
    ON refunds(order_id, created_at DESC);
