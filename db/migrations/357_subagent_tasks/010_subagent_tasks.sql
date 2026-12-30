-- Фоновые задачи саб-агентов: связь родителя со скрытым запуском воркера,
-- поколения инструкций и доставка результата (PII — только в инструкциях).

ALTER TABLE app.conversations DROP CONSTRAINT IF EXISTS conversations_kind_check;
ALTER TABLE app.conversations
    ADD CONSTRAINT conversations_kind_check
    CHECK (conversation_kind IN ('chat', 'research', 'subagent'));

ALTER TABLE app.runs DROP CONSTRAINT IF EXISTS runs_execution_class_check;
ALTER TABLE app.runs
    ADD CONSTRAINT runs_execution_class_check
    CHECK (execution_class IN (
        'interactive', 'goal', 'watch', 'research', 'scheduled',
        'speculative_fork', 'subagent', 'subagent_followup'
    ));

ALTER TABLE app.notifications
    DROP CONSTRAINT IF EXISTS notifications_kind_check;
ALTER TABLE app.notifications
    ADD CONSTRAINT notifications_kind_check CHECK (
        kind IN (
            'goal.ready',
            'memory.updated',
            'trigger.awaiting_decision',
            'trigger.paused_failures',
            'trigger.budget_exhausted',
            'skill.proposal_ready',
            'skill.auto_applied',
            'subagent_task_ready'
        )
    );

ALTER TABLE app.notifications
    DROP CONSTRAINT IF EXISTS notifications_artifact_type_check;
ALTER TABLE app.notifications
    ADD CONSTRAINT notifications_artifact_type_check CHECK (
        artifact_type IN (
            'goal', 'watch_cycle', 'memory_revision',
            'user_trigger', 'skill_proposal', 'subagent_task'
        )
    );

CREATE TABLE IF NOT EXISTS app.subagent_tasks (
    task_id UUID PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    parent_conversation_id TEXT NOT NULL
        REFERENCES app.conversations (conversation_id) ON DELETE CASCADE,
    parent_run_id TEXT NOT NULL,
    root_run_id TEXT NOT NULL,
    goal_id TEXT NULL,
    task_conversation_id TEXT NOT NULL UNIQUE
        REFERENCES app.conversations (conversation_id) ON DELETE CASCADE,
    agent_name TEXT NOT NULL CHECK (length(agent_name) > 0),
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    workspace_access TEXT NOT NULL
        CHECK (workspace_access IN ('none', 'artifacts', 'exclusive')),
    status TEXT NOT NULL
        CHECK (status IN ('active', 'succeeded', 'failed', 'cancelled', 'expired')),

    generation INT NOT NULL DEFAULT 1 CHECK (generation >= 1),
    settled_generation INT NOT NULL DEFAULT 0 CHECK (settled_generation >= 0),
    delivered_generation INT NOT NULL DEFAULT 0 CHECK (delivered_generation >= 0),
    current_run_id TEXT NULL,
    result_run_id TEXT NULL,
    error_code TEXT NULL,

    cancel_requested_at TIMESTAMPTZ NULL,
    cancel_source TEXT NULL
        CHECK (cancel_source IS NULL OR cancel_source IN ('model', 'user', 'cascade')),
    wake_run_id TEXT NULL,
    wake_attempts INT NOT NULL DEFAULT 0 CHECK (wake_attempts >= 0),
    wake_after TIMESTAMPTZ NULL,

    deadline_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ NULL,

    CONSTRAINT subagent_tasks_generation_order_check CHECK (
        settled_generation <= generation
        AND delivered_generation <= settled_generation
    ),
    CONSTRAINT subagent_tasks_terminal_check CHECK (
        (status = 'active' AND finished_at IS NULL)
        OR (status <> 'active' AND finished_at IS NOT NULL
            AND settled_generation = generation)
    )
);

CREATE TABLE IF NOT EXISTS app.subagent_task_inputs (
    task_id UUID NOT NULL REFERENCES app.subagent_tasks (task_id) ON DELETE CASCADE,
    generation INT NOT NULL CHECK (generation >= 1),
    instruction TEXT NOT NULL CHECK (length(instruction) > 0),
    source_run_id TEXT NOT NULL,
    source_tool_call_id TEXT NOT NULL,
    run_id TEXT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (task_id, generation),
    CONSTRAINT subagent_task_inputs_call_uniq UNIQUE (source_run_id, source_tool_call_id)
);

CREATE INDEX IF NOT EXISTS subagent_tasks_parent_idx
    ON app.subagent_tasks (user_id, parent_conversation_id, created_at DESC);
CREATE INDEX IF NOT EXISTS subagent_tasks_active_idx
    ON app.subagent_tasks (updated_at) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS subagent_tasks_undelivered_idx
    ON app.subagent_tasks (parent_conversation_id, finished_at)
    WHERE status <> 'active' AND delivered_generation < settled_generation;
CREATE UNIQUE INDEX IF NOT EXISTS subagent_tasks_exclusive_writer_uniq
    ON app.subagent_tasks (parent_conversation_id)
    WHERE status = 'active' AND workspace_access = 'exclusive';

COMMENT ON TABLE app.subagent_tasks IS
    'Фоновые задачи саб-агентов: связь родителя со скрытым запуском и доставка результата.';
COMMENT ON TABLE app.subagent_task_inputs IS
    'Инструкции задачи по generation (PII); одна строка на start/update.';
