-- SpeculativeFork: группы ветвления (предложение/спекулятивный авто-запуск) и
-- две read-only ветки; исходный ответ не копируется, только краткая выдержка.

CREATE TABLE IF NOT EXISTS app.fork_groups (
    group_id UUID PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    source_conversation_id TEXT NOT NULL REFERENCES app.conversations (conversation_id) ON DELETE CASCADE,
    source_run_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('proposal', 'speculative')),
    status TEXT NOT NULL CHECK (status IN ('proposed', 'dismissed', 'accepted', 'running', 'adjudicating', 'decided', 'tied', 'failed')),
    suggestion TEXT NOT NULL CHECK (suggestion IN ('propose_fork', 'speculative_auto_fork')),
    confidence DOUBLE PRECISION NULL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    source_title TEXT NOT NULL DEFAULT '',
    source_excerpt TEXT NOT NULL DEFAULT '',
    winner_branch_id UUID NULL,
    adjudication JSONB NULL CHECK (adjudication IS NULL OR jsonb_typeof(adjudication) = 'object'),
    error_code TEXT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_at TIMESTAMPTZ NULL,
    finished_at TIMESTAMPTZ NULL,
    CONSTRAINT fork_groups_source_run_uniq UNIQUE (source_run_id),
    CONSTRAINT fork_groups_source_excerpt_len_check CHECK (length(source_excerpt) <= 280),
    CONSTRAINT fork_groups_kind_suggestion_check CHECK (
        (kind = 'proposal' AND suggestion = 'propose_fork')
        OR (kind = 'speculative' AND suggestion = 'speculative_auto_fork')
    ),
    CONSTRAINT fork_groups_kind_status_check CHECK (
        (kind = 'proposal' AND status IN ('proposed', 'dismissed', 'accepted'))
        OR (kind = 'speculative' AND status IN ('running', 'adjudicating', 'decided', 'tied', 'failed'))
    ),
    CONSTRAINT fork_groups_status_consistency_check CHECK (
        (status = 'proposed' AND decided_at IS NULL AND finished_at IS NULL AND winner_branch_id IS NULL AND adjudication IS NULL)
        OR (status IN ('dismissed', 'accepted') AND decided_at IS NOT NULL AND finished_at IS NULL AND winner_branch_id IS NULL AND adjudication IS NULL)
        OR (status IN ('running', 'adjudicating') AND finished_at IS NULL AND winner_branch_id IS NULL AND decided_at IS NULL)
        OR (status = 'decided' AND finished_at IS NOT NULL AND winner_branch_id IS NOT NULL AND decided_at IS NULL)
        OR (status = 'tied' AND finished_at IS NOT NULL AND winner_branch_id IS NULL AND decided_at IS NULL)
        OR (status = 'failed' AND finished_at IS NOT NULL AND winner_branch_id IS NULL AND decided_at IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS fork_groups_user_conversation_idx
    ON app.fork_groups (user_id, source_conversation_id, created_at DESC);

CREATE INDEX IF NOT EXISTS fork_groups_active_idx
    ON app.fork_groups (user_id, created_at DESC)
    WHERE status IN ('running', 'adjudicating');

CREATE TABLE IF NOT EXISTS app.fork_group_branches (
    branch_id UUID PRIMARY KEY,
    group_id UUID NOT NULL REFERENCES app.fork_groups (group_id) ON DELETE CASCADE,
    branch_index INT NOT NULL CHECK (branch_index BETWEEN 0 AND 1),
    conversation_id TEXT NOT NULL REFERENCES app.conversations (conversation_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL,
    strategy TEXT NOT NULL CHECK (strategy IN ('direct', 'alternative')),
    adopted_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT fork_group_branches_group_index_uniq UNIQUE (group_id, branch_index),
    CONSTRAINT fork_group_branches_conversation_uniq UNIQUE (conversation_id),
    CONSTRAINT fork_group_branches_run_uniq UNIQUE (run_id)
);

CREATE INDEX IF NOT EXISTS fork_group_branches_group_idx
    ON app.fork_group_branches (group_id, branch_index);

ALTER TABLE app.runs DROP CONSTRAINT IF EXISTS runs_execution_class_check;
ALTER TABLE app.runs
    ADD CONSTRAINT runs_execution_class_check
    CHECK (execution_class IN ('interactive', 'goal', 'watch', 'research', 'scheduled', 'speculative_fork'));

COMMENT ON TABLE app.fork_groups IS
    'Группы ветвления ForkAdvisor: durable предложение или спекулятивный авто-запуск с исходом арбитража.';
COMMENT ON TABLE app.fork_group_branches IS
    'Две read-only ветки спекулятивной группы: связь с разговором/запуском и факт принятия пользователем.';
COMMENT ON COLUMN app.fork_groups.source_excerpt IS
    'Краткая выдержка исходного ответа (<=280 символов) для карточки; полный текст не копируется.';
COMMENT ON COLUMN app.fork_groups.adjudication IS
    'Структурный итог reverse-арбитража без текстов ответов (outcome/reason/confidence).';
COMMENT ON COLUMN app.fork_group_branches.adopted_at IS
    'Момент явного выбора ветки владельцем: до него скрыта из списков, поиска и кураторов.';
