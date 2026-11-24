ALTER TABLE run_deliveries
    ADD COLUMN commit_message TEXT;

UPDATE run_deliveries
SET commit_message = 'RepoPilot Run ' || run_id::text;

ALTER TABLE run_deliveries
    ALTER COLUMN commit_message SET NOT NULL;
