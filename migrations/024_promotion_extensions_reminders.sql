-- Promotion extension checkout and exactly-once 15-minute reminders.
ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS extension_of_promotion_id UUID REFERENCES promotions(id);
ALTER TABLE promotions
    ADD COLUMN IF NOT EXISTS reminder_sent_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS promotions_reminder_due_idx
    ON promotions(ends_at)
    WHERE status='live' AND reminder_sent_at IS NULL;
