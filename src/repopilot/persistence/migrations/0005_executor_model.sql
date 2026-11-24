ALTER TABLE model_settings ADD COLUMN executor_base_url TEXT NOT NULL DEFAULT '';
ALTER TABLE model_settings ADD COLUMN executor_model TEXT NOT NULL DEFAULT '';
ALTER TABLE model_settings ADD COLUMN executor_api_key TEXT NOT NULL DEFAULT '';
