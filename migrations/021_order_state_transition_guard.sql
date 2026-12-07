-- Enforce a conservative order state graph while retaining legacy status labels
-- still emitted by the current payment watcher during the staged migration.
CREATE OR REPLACE FUNCTION validate_order_state_transition() RETURNS trigger AS $$
DECLARE
    allowed BOOLEAN := FALSE;
BEGIN
    IF NEW.status IS NOT DISTINCT FROM OLD.status THEN
        RETURN NEW;
    END IF;

    allowed := CASE OLD.status
        WHEN 'created' THEN NEW.status IN ('awaiting_payment','cancelled')
        WHEN 'awaiting_payment' THEN NEW.status IN
            ('underpaid','partially_paid','paid','overpaid','expired','cancelled','refunded','late_payment_review')
        WHEN 'underpaid' THEN NEW.status IN
            ('underpaid','partially_paid','paid','overpaid','expired','cancelled','refunded','late_payment_review')
        WHEN 'partially_paid' THEN NEW.status IN
            ('partially_paid','paid','overpaid','expired','cancelled','refunded','late_payment_review')
        WHEN 'paid' THEN NEW.status IN
            ('paid','overpaid','queued','live','ended','rejected','refunded')
        WHEN 'overpaid' THEN NEW.status IN
            ('overpaid','payment_review','queued','refunded')
        WHEN 'payment_review' THEN NEW.status IN ('payment_review','queued','refunded','rejected')
        WHEN 'queued' THEN NEW.status IN ('queued','live','rejected','refunded','cancelled')
        WHEN 'live' THEN NEW.status IN ('live','ended','rejected','refunded')
        WHEN 'ended' THEN NEW.status IN ('ended','refunded')
        WHEN 'expired' THEN NEW.status IN ('expired','late_payment_review','refunded')
        WHEN 'late_payment_review' THEN NEW.status IN ('late_payment_review','refunded')
        WHEN 'rejected' THEN NEW.status IN ('rejected','refunded')
        WHEN 'cancelled' THEN NEW.status IN ('cancelled','refunded')
        WHEN 'refunded' THEN NEW.status IN ('refunded')
        ELSE FALSE
    END;

    IF NOT allowed THEN
        RAISE EXCEPTION 'Invalid promotion order state transition: % -> %',
            OLD.status, NEW.status USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS orders_validate_state_trigger ON orders;
CREATE TRIGGER orders_validate_state_trigger
BEFORE UPDATE OF status ON orders
FOR EACH ROW EXECUTE FUNCTION validate_order_state_transition();
