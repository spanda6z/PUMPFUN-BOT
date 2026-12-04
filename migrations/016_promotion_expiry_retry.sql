ALTER TABLE promotions
    ADD COLUMN IF NOT EXISTS expiry_edit_pending BOOLEAN NOT NULL DEFAULT FALSE;
CREATE INDEX IF NOT EXISTS promotions_expiry_retry_idx
    ON promotions(status,expiry_edit_pending,ends_at)
    WHERE status='expired' AND expiry_edit_pending=TRUE;
