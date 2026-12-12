-- Цель: ограниченный делегированный результат и проверяемые шаги.
-- Цель живёт в разговоре; открытая цель на разговор одна. Артефакт приходит
-- ссылкой на существующий документ, а не копией текста. Внешний контекст
-- цели (если пользователь его задал) фиксируется ссылкой `context_ref`.

CREATE TABLE IF NOT EXISTS app.goals (
    goal_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    title TEXT NOT NULL,
    result_contract TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    profile_version INTEGER,
    context_ref TEXT,
    steps JSONB NOT NULL DEFAULT '[]'::jsonb,
    artifact_type TEXT,
    artifact_ref TEXT,
    artifact_version INTEGER,
    budget_tokens BIGINT,
    budget_cost_usd NUMERIC(12, 4),
    budget_wall_sec INTEGER,
    consumed_tokens BIGINT NOT NULL DEFAULT 0,
    consumed_cost_usd NUMERIC(12, 4) NOT NULL DEFAULT 0,
    consumed_wall_sec INTEGER NOT NULL DEFAULT 0,
    blocking_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_at TIMESTAMPTZ,
    CONSTRAINT goals_status_check CHECK (
        status IN ('draft', 'running', 'awaiting_review', 'completed', 'degraded', 'rejected', 'paused', 'cancelled')
    ),
    CONSTRAINT goals_artifact_type_check CHECK (
        artifact_type IS NULL OR artifact_type IN ('document')
    )
);

COMMENT ON COLUMN app.goals.context_ref IS
    'Ссылка на зафиксированный внешний контекст цели, если пользователь его задал.';

-- Одна открытая цель на разговор: вторая отклоняется до закрытия первой.
CREATE UNIQUE INDEX IF NOT EXISTS goals_open_conversation_uniq
    ON app.goals (conversation_id)
    WHERE status IN ('draft', 'running', 'awaiting_review', 'paused');

-- Список владельца: «Цели» от новых к старым.
CREATE INDEX IF NOT EXISTS goals_user_created_idx
    ON app.goals (user_id, created_at DESC, goal_id DESC);

-- Связь цель ↔ запуск: история исполнения и идемпотентное начисление бюджета.
CREATE TABLE IF NOT EXISTS app.goal_runs (
    goal_id TEXT NOT NULL REFERENCES app.goals (goal_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES app.runs (run_id) ON DELETE CASCADE,
    charged_at TIMESTAMPTZ,
    usage_tokens BIGINT,
    cost_usd NUMERIC(12, 4),
    wall_sec INTEGER,
    PRIMARY KEY (goal_id, run_id)
);
