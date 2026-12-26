-- migrate:up
ALTER TABLE app.tender_lot_limits
  ADD COLUMN unit_price_limits_json jsonb NOT NULL DEFAULT '[]'::jsonb
  CHECK (jsonb_typeof(unit_price_limits_json) = 'array');

GRANT UPDATE (unit_price_limits_json) ON app.tender_lot_limits TO app_web;

-- migrate:down
ALTER TABLE app.tender_lot_limits
  DROP COLUMN unit_price_limits_json;
