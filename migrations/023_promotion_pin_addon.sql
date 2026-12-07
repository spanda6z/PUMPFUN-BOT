-- Persist the one-hour pin add-on independently from package tier.
ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS pin_addon BOOLEAN NOT NULL DEFAULT FALSE;
