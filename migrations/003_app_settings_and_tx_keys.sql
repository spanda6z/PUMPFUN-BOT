CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE seen_transactions DROP CONSTRAINT IF EXISTS seen_transactions_pkey;
ALTER TABLE seen_transactions ADD CONSTRAINT seen_transactions_pkey PRIMARY KEY (signature, mint);
