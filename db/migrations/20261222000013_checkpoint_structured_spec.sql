-- migrate:up
ALTER TABLE app.checkpoints
  ADD COLUMN structured_spec_json jsonb NOT NULL DEFAULT '{}'::jsonb
  CHECK (jsonb_typeof(structured_spec_json) = 'object');

GRANT UPDATE (structured_spec_json) ON app.checkpoints TO app_web;

-- migrate:down
ALTER TABLE app.checkpoints
  DROP COLUMN structured_spec_json;
