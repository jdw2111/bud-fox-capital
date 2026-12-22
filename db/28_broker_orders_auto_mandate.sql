-- Allow 'auto_mandate' as a valid source_type in broker_orders audit log
ALTER TABLE broker_orders DROP CONSTRAINT IF EXISTS broker_orders_source_type_check;
ALTER TABLE broker_orders
    ADD CONSTRAINT broker_orders_source_type_check
    CHECK (source_type = ANY (ARRAY['approval'::text, 'model_portfolio'::text, 'manual'::text, 'auto_mandate'::text]));
