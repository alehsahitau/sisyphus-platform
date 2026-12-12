-- ============================================================================
-- LangGraph Postgres Persistence Layer (`langgraph-checkpoint-postgres` 3.2.x)
-- ============================================================================
--
-- Схема `langgraph` — checkpointer/store; `app` — прикладные таблицы (миграции);
-- `maintenance` — retention-функции.

CREATE SCHEMA IF NOT EXISTS langgraph;
CREATE SCHEMA IF NOT EXISTS app;
CREATE SCHEMA IF NOT EXISTS maintenance;

-- ----------------------------------------------------------------------------
-- 1. Таблицы Checkpointer в схеме `langgraph`
-- ----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS langgraph.checkpoint_migrations (
    v INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS langgraph.checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type TEXT,
    checkpoint JSONB NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::JSONB,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);

CREATE TABLE IF NOT EXISTS langgraph.checkpoint_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    version TEXT NOT NULL,
    type TEXT NOT NULL,
    blob BYTEA,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);

CREATE TABLE IF NOT EXISTS langgraph.checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    type TEXT,
    blob BYTEA NOT NULL,
    task_path TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

ALTER TABLE langgraph.checkpoint_blobs ALTER COLUMN blob DROP NOT NULL;
ALTER TABLE langgraph.checkpoint_writes ADD COLUMN IF NOT EXISTS task_path TEXT NOT NULL DEFAULT '';

-- Hot-политика для новых записей чекпоинтов: STORAGE EXTERNAL
ALTER TABLE langgraph.checkpoints
    ALTER COLUMN checkpoint SET STORAGE EXTERNAL,
    ALTER COLUMN metadata SET STORAGE EXTERNAL;
ALTER TABLE langgraph.checkpoint_blobs
    ALTER COLUMN blob SET STORAGE EXTERNAL;
ALTER TABLE langgraph.checkpoint_writes
    ALTER COLUMN blob SET STORAGE EXTERNAL;

INSERT INTO langgraph.checkpoint_migrations (v)
SELECT generate_series(0, 9)
ON CONFLICT (v) DO NOTHING;

-- ----------------------------------------------------------------------------
-- 2. Таблицы Long-Term Memory Store в схеме `langgraph` (`AsyncPostgresStore`)
-- ----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS langgraph.store_migrations (
    v INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS langgraph.store (
    prefix TEXT NOT NULL,
    key TEXT NOT NULL,
    value JSONB NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ,
    ttl_minutes INT,
    PRIMARY KEY (prefix, key)
);

ALTER TABLE langgraph.store ALTER COLUMN value SET STORAGE EXTERNAL;

-- Индексы из миграций AsyncPostgresStore: без них поиск по namespace делает
-- seq scan, а TTL-очистка не находит истёкшие записи.
CREATE INDEX IF NOT EXISTS store_prefix_idx
    ON langgraph.store USING btree (prefix text_pattern_ops);
CREATE INDEX IF NOT EXISTS idx_store_expires_at
    ON langgraph.store (expires_at)
    WHERE expires_at IS NOT NULL;

INSERT INTO langgraph.store_migrations (v)
SELECT generate_series(0, 3)
ON CONFLICT (v) DO NOTHING;

-- ----------------------------------------------------------------------------
-- 3. Дублирование таблиц Checkpointer & Store в `public` (на случай DSN без search_path)
-- ----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS public.checkpoint_migrations (
    v INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS public.checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type TEXT,
    checkpoint JSONB NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::JSONB,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);

CREATE TABLE IF NOT EXISTS public.checkpoint_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    version TEXT NOT NULL,
    type TEXT NOT NULL,
    blob BYTEA,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);

CREATE TABLE IF NOT EXISTS public.checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    type TEXT,
    blob BYTEA NOT NULL,
    task_path TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

ALTER TABLE public.checkpoint_blobs ALTER COLUMN blob DROP NOT NULL;
ALTER TABLE public.checkpoint_writes ADD COLUMN IF NOT EXISTS task_path TEXT NOT NULL DEFAULT '';

ALTER TABLE public.checkpoints
    ALTER COLUMN checkpoint SET STORAGE EXTERNAL,
    ALTER COLUMN metadata SET STORAGE EXTERNAL;
ALTER TABLE public.checkpoint_blobs
    ALTER COLUMN blob SET STORAGE EXTERNAL;
ALTER TABLE public.checkpoint_writes
    ALTER COLUMN blob SET STORAGE EXTERNAL;

INSERT INTO public.checkpoint_migrations (v)
SELECT generate_series(0, 9)
ON CONFLICT (v) DO NOTHING;

CREATE TABLE IF NOT EXISTS public.store_migrations (
    v INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS public.store (
    prefix TEXT NOT NULL,
    key TEXT NOT NULL,
    value JSONB NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ,
    ttl_minutes INT,
    PRIMARY KEY (prefix, key)
);

ALTER TABLE public.store ALTER COLUMN value SET STORAGE EXTERNAL;

CREATE INDEX IF NOT EXISTS store_prefix_idx
    ON public.store USING btree (prefix text_pattern_ops);
CREATE INDEX IF NOT EXISTS idx_store_expires_at
    ON public.store (expires_at)
    WHERE expires_at IS NOT NULL;

INSERT INTO public.store_migrations (v)
SELECT generate_series(0, 3)
ON CONFLICT (v) DO NOTHING;
