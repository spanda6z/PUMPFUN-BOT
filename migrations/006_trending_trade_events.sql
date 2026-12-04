CREATE TABLE IF NOT EXISTS trending_trade_events (
    signature TEXT NOT NULL,
    mint TEXT NOT NULL,
    buyer TEXT NOT NULL,
    sol_amount NUMERIC(24,9) NOT NULL DEFAULT 0,
    token_amount NUMERIC(40,9) NOT NULL DEFAULT 0,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(signature, mint)
);
CREATE INDEX IF NOT EXISTS trending_trade_mint_time_idx
    ON trending_trade_events(mint, observed_at DESC);
CREATE INDEX IF NOT EXISTS trending_trade_buyer_time_idx
    ON trending_trade_events(buyer, observed_at DESC);
