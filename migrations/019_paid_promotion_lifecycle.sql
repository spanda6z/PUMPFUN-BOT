-- Paid promotion lifecycle foundation: auditable order states, configurable catalogue,
-- capacity/queue metadata, and idempotent engagement tracking.
ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS package_price_sol NUMERIC(20,9),
    ADD COLUMN IF NOT EXISTS add_on_lamports BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS custom_url TEXT,
    ADD COLUMN IF NOT EXISTS media_file_id TEXT,
    ADD COLUMN IF NOT EXISTS queue_joined_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS estimated_start_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS ended_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS refunded_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS refund_lamports BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS refund_signature TEXT,
    ADD COLUMN IF NOT EXISTS checkout_message_id BIGINT,
    ADD COLUMN IF NOT EXISTS source_entrypoint TEXT;

ALTER TABLE promotions
    ADD COLUMN IF NOT EXISTS dm_message_id BIGINT,
    ADD COLUMN IF NOT EXISTS reposted_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS pinned_until TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS custom_url TEXT,
    ADD COLUMN IF NOT EXISTS media_file_id TEXT,
    ADD COLUMN IF NOT EXISTS ended_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS order_state_events (
    id BIGSERIAL PRIMARY KEY,
    order_id UUID NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    from_state TEXT,
    to_state TEXT NOT NULL,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor_user_id BIGINT,
    reason TEXT,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS order_state_events_order_idx
    ON order_state_events(order_id, changed_at DESC);

-- Backfill current state so each existing order has an auditable starting point.
INSERT INTO order_state_events(order_id, from_state, to_state, changed_at, reason)
SELECT id, NULL, status, created_at, 'migration backfill'
FROM orders o
WHERE NOT EXISTS (
    SELECT 1 FROM order_state_events e WHERE e.order_id=o.id
);

CREATE OR REPLACE FUNCTION record_order_state_change() RETURNS trigger AS $$
BEGIN
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        INSERT INTO order_state_events(order_id, from_state, to_state, changed_at, reason)
        VALUES(NEW.id, OLD.status, NEW.status, NOW(), 'database status update');
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS orders_state_history_trigger ON orders;
CREATE TRIGGER orders_state_history_trigger
AFTER UPDATE OF status ON orders
FOR EACH ROW EXECUTE FUNCTION record_order_state_change();

CREATE TABLE IF NOT EXISTS promotion_queue_events (
    id BIGSERIAL PRIMARY KEY,
    order_id UUID NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    tier TEXT NOT NULL CHECK (tier IN ('starter','boost','premium')),
    joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    estimated_start_at TIMESTAMPTZ,
    dequeued_at TIMESTAMPTZ,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS promotion_queue_fifo_idx
    ON promotion_queue_events(tier, joined_at)
    WHERE dequeued_at IS NULL;

CREATE TABLE IF NOT EXISTS promotion_clicks (
    id BIGSERIAL PRIMARY KEY,
    promotion_id UUID NOT NULL REFERENCES promotions(id) ON DELETE CASCADE,
    click_type TEXT NOT NULL CHECK (click_type IN ('buy','chart','website')),
    clicked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    telegram_user_id BIGINT
);
CREATE INDEX IF NOT EXISTS promotion_clicks_promo_idx
    ON promotion_clicks(promotion_id, clicked_at DESC);

CREATE TABLE IF NOT EXISTS promotion_bans (
    mint TEXT PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT '',
    created_by BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Default catalogue is stored as data and can be edited by the owner at runtime.
-- Existing operator values are preserved with ON CONFLICT DO NOTHING.
INSERT INTO app_settings(key,value) VALUES
 ('promo_price_starter_3h','1.0'),('promo_price_starter_6h','1.8'),
 ('promo_price_starter_12h','3.2'),('promo_price_starter_24h','5.6'),
 ('promo_price_boost_3h','1.5'),('promo_price_boost_6h','2.7'),
 ('promo_price_boost_12h','4.8'),('promo_price_boost_24h','8.4'),
 ('promo_price_premium_3h','3.0'),('promo_price_premium_6h','5.4'),
 ('promo_price_premium_12h','9.6'),('promo_price_premium_24h','16.8'),
 ('promo_addon_pin_1h','0.3'),('promo_addon_custom_url','0.1'),
 ('promo_addon_media','0.1'),
 ('promo_slots_starter','10'),('promo_slots_boost','5'),('promo_slots_premium','3'),
 ('promo_min_liquidity_usd','5000')
ON CONFLICT(key) DO NOTHING;
