ALTER TABLE runs ADD COLUMN lease_expires_at TIMESTAMP WITH TIME ZONE;

UPDATE runs
SET lease_expires_at = clock_timestamp() - interval '1 second'
WHERE status = 'running';

CREATE INDEX runs_recovery ON runs (lease_expires_at, created_at, id)
    WHERE status = 'running';
