ALTER TABLE trending_snapshots ADD COLUMN IF NOT EXISTS dex_url TEXT;

CREATE TABLE IF NOT EXISTS trending_history (
    id BIGSERIAL PRIMARY KEY,
    mint TEXT NOT NULL,
    symbol TEXT,
    name TEXT,
    snapshot_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    price_usd NUMERIC(24,12),
    market_cap_usd NUMERIC(24,2),
    liquidity_usd NUMERIC(24,2),
    volume_5m NUMERIC(24,2),
    volume_1h NUMERIC(24,2),
    volume_24h NUMERIC(24,2),
    buys_5m BIGINT,
    sells_5m BIGINT,
    score DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS trending_history_mint_time_idx
    ON trending_history(mint, snapshot_at DESC);
CREATE INDEX IF NOT EXISTS trending_history_time_idx
    ON trending_history(snapshot_at DESC);
