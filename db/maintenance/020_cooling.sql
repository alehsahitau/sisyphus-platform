/* Охлаждение данных: сжатие горячих колонок и индексы под retention.
 *
 * Партиционирование здесь сознательно не включено. `app.run_events` имеет
 * глобальный UNIQUE(event_id) и PK(run_id, seq): декларативное партиционирование
 * по времени потребовало бы включить ключ разбиения во все уникальные ключи и
 * сломало бы дедупликацию доставки. Замена таблицы на партиционированную —
 * отдельная миграция с переносом данных и окном простоя; до неё охлаждение
 * обеспечивают батчевый retention (010_retention.sql) и сжатие колонок.
 *
 * SET COMPRESSION меняет способ TOAST-сжатия только для новых записей и не
 * переписывает таблицу; существующие строки остаются как есть.
 */

-- ============================================================================
-- Сжатие крупных текстовых/JSONB/BYTEA-колонок (PostgreSQL 14+)
-- ============================================================================

ALTER TABLE app.run_events ALTER COLUMN payload SET COMPRESSION lz4;
ALTER TABLE app.operations ALTER COLUMN request SET COMPRESSION lz4;
ALTER TABLE app.operations ALTER COLUMN result SET COMPRESSION lz4;
ALTER TABLE app.proposals ALTER COLUMN before_text SET COMPRESSION lz4;
ALTER TABLE app.proposals ALTER COLUMN after_text SET COMPRESSION lz4;
ALTER TABLE app.proposals ALTER COLUMN rationale SET COMPRESSION lz4;
ALTER TABLE app.proposals ALTER COLUMN evidence SET COMPRESSION lz4;
ALTER TABLE app.messages ALTER COLUMN content SET COMPRESSION lz4;
ALTER TABLE app.messages ALTER COLUMN caveat SET COMPRESSION lz4;
ALTER TABLE app.memories ALTER COLUMN content SET COMPRESSION lz4;
ALTER TABLE app.memories ALTER COLUMN value SET COMPRESSION lz4;
ALTER TABLE app.memories ALTER COLUMN source_refs SET COMPRESSION lz4;
ALTER TABLE app.memory_events ALTER COLUMN metadata SET COMPRESSION lz4;
ALTER TABLE app.run_inputs ALTER COLUMN prompt SET COMPRESSION lz4;

-- `langgraph.checkpoint_*` намеренно используют STORAGE EXTERNAL (bootstrap):
-- PostgreSQL не сжимает EXTERNAL-колонки, поэтому `SET COMPRESSION` для них был
-- бы no-op. Для горячего состояния выбран приоритет доступа, а не размер.

-- LangGraph живёт только в `langgraph`; копии в `public` запрещены и
-- удаляются `040_drop_public_langgraph_copies.sql`.

-- ============================================================================
-- Индексы под предикаты retention
-- ============================================================================

-- purge_inactive_conversations: глобальный порядок по updated_at.
CREATE INDEX IF NOT EXISTS conversations_updated_at_idx
    ON app.conversations (updated_at);

-- purge_expired_sessions не различает revoked_at, поэтому обычный индекс по
-- expires_at создаётся миграцией 060_identity/020_session_expiry_index.sql.
-- Частичные индексы для этой функции неприменимы.

-- purge_expired_memories: удалённые и superseded записи.
CREATE INDEX IF NOT EXISTS memories_deleted_idx
    ON app.memories (deleted_at)
    WHERE deleted_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS memories_superseded_idx
    ON app.memories (created_at)
    WHERE status = 'superseded';

-- purge_expired_memories: терминальные memory_jobs.
CREATE INDEX IF NOT EXISTS memory_jobs_terminal_idx
    ON app.memory_jobs (updated_at)
    WHERE status IN ('completed', 'discarded', 'failed');

-- purge_memory_events / purge_mcp_call_events: порядок по времени.
CREATE INDEX IF NOT EXISTS memory_events_created_idx
    ON app.memory_events (created_at);
CREATE INDEX IF NOT EXISTS mcp_call_events_created_idx
    ON app.mcp_call_events (created_at);
