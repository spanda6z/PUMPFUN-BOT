-- Global transaction ownership prevents a finalized signature being credited to
-- multiple per-order wallets/orders by retries or malformed RPC responses.
CREATE TABLE IF NOT EXISTS payment_signature_claims (
    signature TEXT PRIMARY KEY,
    order_id UUID NOT NULL REFERENCES orders(id),
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO payment_signature_claims(signature,order_id)
SELECT DISTINCT ON (signature) signature,order_id
FROM payments
ORDER BY signature, observed_at ASC NULLS FIRST
ON CONFLICT(signature) DO NOTHING;

CREATE TABLE IF NOT EXISTS payment_wallet_cursors (
    wallet_address TEXT PRIMARY KEY,
    last_signature TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS payment_wallet_cursors_updated_idx
    ON payment_wallet_cursors(updated_at);
