CREATE TABLE model_settings (
    id INTEGER NOT NULL,
    base_url TEXT NOT NULL,
    model TEXT NOT NULL,
    api_key TEXT NOT NULL,
    CONSTRAINT single_model_settings_row CHECK (id = 1),
    PRIMARY KEY (id)
);

CREATE TABLE github_settings (
    id INTEGER NOT NULL,
    public_key TEXT NOT NULL,
    private_key_ciphertext TEXT NOT NULL,
    api_token_ciphertext TEXT NOT NULL,
    CONSTRAINT single_github_settings_row CHECK (id = 1),
    PRIMARY KEY (id)
);

CREATE TABLE tasks (
    id UUID NOT NULL,
    title TEXT NOT NULL,
    repository_url TEXT NOT NULL,
    baseline_commit TEXT NOT NULL,
    issue_url TEXT NOT NULL,
    source_snapshot JSONB NOT NULL,
    status TEXT NOT NULL,
    revision INTEGER DEFAULT 1 NOT NULL,
    current_goal_version INTEGER DEFAULT 0 NOT NULL,
    approved_goal_version INTEGER,
    approved_at TIMESTAMP WITH TIME ZONE,
    generation_id UUID,
    generation_deadline TIMESTAMP WITH TIME ZONE,
    last_feedback TEXT,
    last_error TEXT,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT task_status CHECK (
        status IN ('draft', 'generating', 'awaiting_approval', 'approved', 'generation_failed')
    ),
    CONSTRAINT task_versions CHECK (revision >= 1 AND current_goal_version >= 0),
    PRIMARY KEY (id)
);

CREATE INDEX tasks_generation_lease ON tasks (generation_deadline)
    WHERE status = 'generating';
CREATE INDEX tasks_recent ON tasks (updated_at DESC, id DESC);

CREATE TABLE task_goals (
    task_id UUID NOT NULL,
    version INTEGER NOT NULL,
    content JSONB NOT NULL,
    model TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
    PRIMARY KEY (task_id, version),
    FOREIGN KEY (task_id) REFERENCES tasks (id)
);

CREATE TABLE task_messages (
    id BIGSERIAL NOT NULL,
    task_id UUID NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    goal_version INTEGER,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT task_message_kind CHECK (kind IN ('source', 'feedback', 'goal', 'approval')),
    PRIMARY KEY (id),
    FOREIGN KEY (task_id) REFERENCES tasks (id)
);

CREATE INDEX task_messages_order ON task_messages (task_id, id);

CREATE TABLE runs (
    id UUID NOT NULL,
    task_id UUID NOT NULL,
    goal_version INTEGER NOT NULL,
    status TEXT NOT NULL,
    cancel_requested BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    started_at TIMESTAMP WITH TIME ZONE,
    finished_at TIMESTAMP WITH TIME ZONE,
    error TEXT,
    image TEXT NOT NULL,
    image_id TEXT,
    setup_command TEXT NOT NULL,
    check_command TEXT NOT NULL,
    source_snapshot JSONB NOT NULL,
    goal_content JSONB NOT NULL,
    model_endpoint TEXT,
    model_name TEXT,
    worker_token UUID,
    report TEXT NOT NULL,
    patch TEXT NOT NULL,
    checks JSONB NOT NULL,
    CONSTRAINT run_status CHECK (
        status IN (
            'queued', 'running', 'completed', 'failed', 'blocked',
            'exhausted', 'cancelled', 'interrupted'
        )
    ),
    CONSTRAINT run_goal_version CHECK (goal_version >= 1),
    PRIMARY KEY (id),
    FOREIGN KEY (task_id, goal_version) REFERENCES task_goals (task_id, version)
);

CREATE UNIQUE INDEX runs_active_task ON runs (task_id)
    WHERE status IN ('queued', 'running');
CREATE INDEX runs_recent ON runs (task_id, created_at, id);
CREATE INDEX runs_queue ON runs (created_at, id) WHERE status = 'queued';

CREATE TABLE run_events (
    id BIGSERIAL NOT NULL,
    run_id UUID NOT NULL,
    kind TEXT NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    CONSTRAINT run_event_kind CHECK (
        kind IN ('context', 'assistant', 'tool_start', 'tool_result', 'check', 'artifact', 'state')
    ),
    PRIMARY KEY (id),
    FOREIGN KEY (run_id) REFERENCES runs (id)
);

CREATE INDEX run_events_order ON run_events (run_id, id);

CREATE TABLE run_deliveries (
    run_id UUID NOT NULL,
    status TEXT NOT NULL,
    branch TEXT NOT NULL UNIQUE,
    attempt_token UUID NOT NULL,
    lease_expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    commit_sha TEXT,
    branch_url TEXT,
    compare_url TEXT,
    error TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    CONSTRAINT run_delivery_status CHECK (status IN ('delivering', 'failed', 'completed')),
    PRIMARY KEY (run_id),
    FOREIGN KEY (run_id) REFERENCES runs (id)
);
