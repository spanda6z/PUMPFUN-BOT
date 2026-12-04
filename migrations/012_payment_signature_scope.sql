ALTER TABLE payments DROP CONSTRAINT IF EXISTS payments_pkey;
ALTER TABLE payments ADD CONSTRAINT payments_pkey PRIMARY KEY(signature, order_id);
