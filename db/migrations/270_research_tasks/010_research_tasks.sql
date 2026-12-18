-- ============================================================================
-- Фоновые исследовательские задачи: карточка 1:1 с обычным durable-запуском.
--
-- `app.research_tasks` хранит пользовательский контракт и итог, а исполнение
-- остаётся в `app.runs`. Скрытый разговор исследования помечается
-- `conversation_kind = 'research'` и не виден обычным маршрутам чата.
-- Класс исполнения `research` исключает такие запуски из истории пользователя.
-- ============================================================================

ALTER TABLE app.conversations
    ADD COLUMN IF NOT EXISTS conversation_kind TEXT NOT NULL DEFAULT 'chat';

ALTER TABLE app.conversations
    DROP CONSTRAINT IF EXISTS conversations_kind_check;
ALTER TABLE app.conversations
    ADD CONSTRAINT conversations_kind_check
    CHECK (conversation_kind IN ('chat', 'research'));

CREATE INDEX IF NOT EXISTS conversations_user_chat_idx
    ON app.conversations (user_id, updated_at DESC)
    WHERE deleted_at IS NULL AND conversation_kind = 'chat';

COMMENT ON COLUMN app.conversations.conversation_kind IS
    'Вид разговора: chat — обычный чат, research — скрытый разговор исследовательской задачи.';

ALTER TABLE app.runs
    DROP CONSTRAINT IF EXISTS runs_execution_class_check;
ALTER TABLE app.runs
    ADD CONSTRAINT runs_execution_class_check
    CHECK (execution_class IN ('interactive', 'goal', 'watch', 'research'));

CREATE TABLE IF NOT EXISTS app.research_tasks (
    research_task_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    title TEXT NOT NULL,
    question TEXT NOT NULL,
    agent_id TEXT NOT NULL DEFAULT 'research_assistant',
    status TEXT NOT NULL,
    run_id TEXT UNIQUE REFERENCES app.runs (run_id) ON DELETE SET NULL,
    conversation_id TEXT,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT research_tasks_status_check CHECK (
        status IN ('queued', 'running', 'completed', 'failed', 'cancelled', 'degraded')
    ),
    CONSTRAINT research_tasks_agent_check CHECK (agent_id = 'research_assistant'),
    CONSTRAINT research_tasks_title_check CHECK (length(title) > 0),
    CONSTRAINT research_tasks_question_check CHECK (length(question) > 0),
    CONSTRAINT research_tasks_run_conversation_check CHECK (
        run_id IS NULL OR conversation_id IS NOT NULL
    )
);

CREATE INDEX IF NOT EXISTS research_tasks_user_created_idx
    ON app.research_tasks (user_id, created_at DESC, research_task_id DESC);

COMMENT ON TABLE app.research_tasks IS
    'Фоновые исследовательские задачи (контракт и статус; PII — вопрос пользователя).';
