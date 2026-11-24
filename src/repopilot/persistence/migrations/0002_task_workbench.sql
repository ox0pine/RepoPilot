ALTER TABLE tasks ADD COLUMN archived_at TIMESTAMP WITH TIME ZONE;

CREATE INDEX tasks_active_recent ON tasks (updated_at DESC, id DESC)
    WHERE archived_at IS NULL;
CREATE INDEX tasks_archived_recent ON tasks (updated_at DESC, id DESC)
    WHERE archived_at IS NOT NULL;
