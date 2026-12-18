/* Retention приложения.
 *
 * Политика:
 *   * `app.messages` — источник истины для UI; история неактивных разговоров
 *     удаляется через 6 месяцев;
 *   * `app.run_events` — транспорт доставки; журнал завершённых запусков
 *     удаляется через 30 дней (текст ответа к этому моменту уже в истории);
 *   * `app.run_messages` — очередь активного запуска: текст обнуляется при
 *     терминале, строка удаляется через сутки после этого;
 *   * `app.sessions` — истёкшие opaque-сессии удаляются через сутки после
 *     `expires_at` (отозванные — по тому же TTL, отдельного прохода нет);
 *   * `app.password_reset_tokens` — истёкшие reset-токены удаляются через сутки
 *     после `expires_at` (использованные — по тому же TTL);
 *   * `app.runs` — терминальные запуски удаляются через 180 дней; каскад
 *     уносит inputs/events/metrics/proposals/decisions/operations;
 *   * `app.mcp_call_events` — технический аудит MCP, 90 дней;
 *   * `app.memory_events` — история изменений памяти, 180 дней;
 *   * `cron.job_run_details` — служебный журнал pg_cron, 30 дней.
 *
 * Функции идемпотентны, работают батчами и под advisory-lock; при отсутствии
 * `pg_cron` доступны для ручного запуска (`make db-cleanup`). Занятый
 * advisory-lock даёт NULL (функция не выполнялась), а 0/N — число удалённых строк.
 */

CREATE SCHEMA IF NOT EXISTS maintenance;

CREATE OR REPLACE FUNCTION maintenance.purge_terminal_run_events(
    p_older_than INTERVAL DEFAULT INTERVAL '30 days',
    p_limit INTEGER DEFAULT 5000
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 4) THEN
        RETURN NULL;
    END IF;

    WITH doomed AS (
        SELECT e.run_id, e.seq
        FROM app.run_events e
        JOIN app.runs r ON r.run_id = e.run_id
        WHERE r.status IN ('completed', 'degraded', 'failed', 'cancelled', 'interrupted')
          AND r.finished_at IS NOT NULL
          AND r.finished_at < (CURRENT_TIMESTAMP - p_older_than)
        ORDER BY r.finished_at
        LIMIT p_limit
    )
    DELETE FROM app.run_events e
    USING doomed d
    WHERE e.run_id = d.run_id
      AND e.seq = d.seq;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

CREATE OR REPLACE FUNCTION maintenance.purge_inactive_conversations(
    p_older_than INTERVAL DEFAULT INTERVAL '6 months',
    p_limit INTEGER DEFAULT 500
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
    v_threads TEXT[];
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 5) THEN
        RETURN NULL;
    END IF;

    WITH doomed AS (
        SELECT c.conversation_id
        FROM app.conversations c
        WHERE c.updated_at < (CURRENT_TIMESTAMP - p_older_than)
          -- Скрытый разговор исследования хранит результат задачи и живёт до удаления аккаунта.
          AND c.conversation_kind = 'chat'
          AND NOT EXISTS (
              SELECT 1
                FROM app.runs r
               WHERE r.conversation_id = c.conversation_id
                 AND r.status IN ('accepted', 'running', 'awaiting_decision')
          )
        ORDER BY c.updated_at
        LIMIT p_limit
    ),
    removed AS (
        DELETE FROM app.conversations c
        USING doomed d
        WHERE c.conversation_id = d.conversation_id
        RETURNING c.thread_id
    )
    SELECT array_agg(DISTINCT thread_id) FILTER (WHERE thread_id <> ''), COUNT(*)::INTEGER
      INTO v_threads, v_deleted
      FROM removed;

    -- Тред живёт ровно столько же, сколько разговор: отдельный retention
    -- чекпоинтов не должен оставлять состояние удалённого чата. Удаление
    -- schema-qualified, потому что search_path функции не включает langgraph.
    IF v_threads IS NOT NULL AND cardinality(v_threads) > 0 THEN
        IF to_regclass('langgraph.checkpoints') IS NOT NULL THEN
            DELETE FROM langgraph.checkpoints WHERE thread_id = ANY(v_threads);
        END IF;
        IF to_regclass('langgraph.checkpoint_writes') IS NOT NULL THEN
            DELETE FROM langgraph.checkpoint_writes WHERE thread_id = ANY(v_threads);
        END IF;
        IF to_regclass('langgraph.checkpoint_blobs') IS NOT NULL THEN
            DELETE FROM langgraph.checkpoint_blobs WHERE thread_id = ANY(v_threads);
        END IF;
    END IF;

    RETURN v_deleted;
END;
$$;


CREATE OR REPLACE FUNCTION maintenance.purge_deleted_conversations(
    p_older_than INTERVAL DEFAULT INTERVAL '30 days',
    p_limit INTEGER DEFAULT 5000
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 12) THEN
        RETURN NULL;
    END IF;

    -- Окно в 30 дней перекрывает «забытую вкладку»: после него запоздалая
    -- запись и так не восстановит удалённый чат, а значит tombstone больше
    -- не нужен. Раньше срока строки не трогаются, иначе гонка «удаление →
    -- повторная отправка хода» снова открыла бы разговор.
    WITH doomed AS (
        SELECT conversation_id
        FROM app.deleted_conversations
        WHERE deleted_at < (CURRENT_TIMESTAMP - p_older_than)
        ORDER BY deleted_at
        LIMIT p_limit
    )
    DELETE FROM app.deleted_conversations t
    USING doomed d
    WHERE t.conversation_id = d.conversation_id;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;


CREATE OR REPLACE FUNCTION maintenance.purge_soft_deleted_conversations(
    p_older_than INTERVAL DEFAULT INTERVAL '7 days',
    p_limit INTEGER DEFAULT 500
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance, langgraph
SET timezone = 'UTC'
AS $$
DECLARE
    v_removed INTEGER := 0;
    v_ids TEXT[];
    v_threads TEXT[];
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 13) THEN
        RETURN NULL;
    END IF;

    SELECT array_agg(conversation_id) INTO v_ids FROM (
        SELECT conversation_id
        FROM app.conversations
        WHERE deleted_at IS NOT NULL
          AND deleted_at < (CURRENT_TIMESTAMP - p_older_than)
        ORDER BY deleted_at
        LIMIT p_limit
    ) doomed;
    IF v_ids IS NULL THEN
        RETURN 0;
    END IF;

    SELECT array_agg(DISTINCT thread_id) INTO v_threads FROM (
        SELECT thread_id FROM app.conversations WHERE conversation_id = ANY (v_ids)
        UNION
        SELECT thread_id FROM app.runs WHERE conversation_id = ANY (v_ids)
    ) threads
    WHERE thread_id IS NOT NULL AND thread_id <> '';

    IF v_threads IS NOT NULL THEN
        IF to_regclass('langgraph.checkpoint_writes') IS NOT NULL THEN
            DELETE FROM langgraph.checkpoint_writes WHERE thread_id = ANY (v_threads);
        END IF;
        IF to_regclass('langgraph.checkpoint_blobs') IS NOT NULL THEN
            DELETE FROM langgraph.checkpoint_blobs WHERE thread_id = ANY (v_threads);
        END IF;
        IF to_regclass('langgraph.checkpoints') IS NOT NULL THEN
            DELETE FROM langgraph.checkpoints WHERE thread_id = ANY (v_threads);
        END IF;
        IF to_regclass('public.checkpoint_writes') IS NOT NULL THEN
            DELETE FROM public.checkpoint_writes WHERE thread_id = ANY (v_threads);
        END IF;
        IF to_regclass('public.checkpoint_blobs') IS NOT NULL THEN
            DELETE FROM public.checkpoint_blobs WHERE thread_id = ANY (v_threads);
        END IF;
        IF to_regclass('public.checkpoints') IS NOT NULL THEN
            DELETE FROM public.checkpoints WHERE thread_id = ANY (v_threads);
        END IF;
    END IF;

    -- Запуски удаляются раньше разговора: у них нет FK, и оставленный журнал
    -- хранил бы финальный текст ответа после физической очистки чата.
    DELETE FROM app.runs WHERE conversation_id = ANY (v_ids);
    DELETE FROM app.conversations WHERE conversation_id = ANY (v_ids);
    GET DIAGNOSTICS v_removed = ROW_COUNT;
    RETURN v_removed;
END;
$$;


CREATE OR REPLACE FUNCTION maintenance.purge_expired_sessions(
    p_older_than INTERVAL DEFAULT INTERVAL '1 day',
    p_limit INTEGER DEFAULT 5000
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 7) THEN
        RETURN NULL;
    END IF;

    -- Активные и отозванные сессии: один батч на p_limit. Предикат не различает
    -- `revoked_at`, поэтому нужен обычный индекс по `expires_at` (не частичный).
    WITH doomed AS (
        SELECT session_id
        FROM app.sessions
        WHERE expires_at < (CURRENT_TIMESTAMP - p_older_than)
        ORDER BY expires_at
        LIMIT p_limit
    )
    DELETE FROM app.sessions s
    USING doomed d
    WHERE s.session_id = d.session_id;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

CREATE OR REPLACE FUNCTION maintenance.purge_expired_password_reset_tokens(
    p_older_than INTERVAL DEFAULT INTERVAL '1 day',
    p_limit INTEGER DEFAULT 5000
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 11) THEN
        RETURN NULL;
    END IF;

    -- Предикат включает использованные токены, поэтому частичный индекс
    -- `prt_expiry_idx` здесь не применим: таблица мала и скан по `expires_at`
    -- дешевле второго индекса.
    WITH doomed AS (
        SELECT token_hash
        FROM app.password_reset_tokens
        WHERE expires_at < (CURRENT_TIMESTAMP - p_older_than)
        ORDER BY expires_at
        LIMIT p_limit
    )
    DELETE FROM app.password_reset_tokens t
    USING doomed d
    WHERE t.token_hash = d.token_hash;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;


CREATE OR REPLACE FUNCTION maintenance.purge_expired_memories(
    p_deleted_older_than INTERVAL DEFAULT INTERVAL '30 days',
    p_superseded_older_than INTERVAL DEFAULT INTERVAL '180 days',
    p_limit INTEGER DEFAULT 5000
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
    v_count INTEGER := 0;
BEGIN
    IF p_deleted_older_than IS NULL
       OR p_deleted_older_than <= INTERVAL '0'
       OR p_superseded_older_than IS NULL
       OR p_superseded_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected positive retention intervals and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 6) THEN
        RETURN NULL;
    END IF;

    WITH doomed AS (
        SELECT memory_id
        FROM app.memories
        WHERE (deleted_at IS NOT NULL AND deleted_at < (CURRENT_TIMESTAMP - p_deleted_older_than))
           OR (status = 'expired' AND expires_at IS NOT NULL
               AND expires_at < (CURRENT_TIMESTAMP - p_deleted_older_than))
           OR (status = 'superseded' AND created_at < (CURRENT_TIMESTAMP - p_superseded_older_than))
        ORDER BY created_at
        LIMIT p_limit
    )
    DELETE FROM app.memories m USING doomed d WHERE m.memory_id = d.memory_id;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    v_deleted := v_deleted + v_count;

    WITH doomed AS (
        SELECT user_id, source_segment_id, slot_key
          FROM app.memory_suppressions
         WHERE expires_at <= CURRENT_TIMESTAMP
         LIMIT p_limit
    )
    DELETE FROM app.memory_suppressions s
     USING doomed d
     WHERE s.user_id = d.user_id
       AND s.source_segment_id = d.source_segment_id
       AND s.slot_key = d.slot_key;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    v_deleted := v_deleted + v_count;

    WITH doomed AS (
        SELECT job_id
          FROM app.memory_jobs
         WHERE status IN ('completed', 'discarded', 'failed')
           AND updated_at < (CURRENT_TIMESTAMP - p_deleted_older_than)
         LIMIT p_limit
    )
    DELETE FROM app.memory_jobs j USING doomed d WHERE j.job_id = d.job_id;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    v_deleted := v_deleted + v_count;

    RETURN v_deleted;
END;
$$;

CREATE OR REPLACE FUNCTION maintenance.purge_terminal_runs(
    p_older_than INTERVAL DEFAULT INTERVAL '180 days',
    p_limit INTEGER DEFAULT 500
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 8) THEN
        RETURN NULL;
    END IF;

    WITH doomed AS (
        SELECT run_id
        FROM app.runs
        WHERE status IN ('completed', 'degraded', 'failed', 'cancelled', 'interrupted')
          AND finished_at IS NOT NULL
          AND finished_at < (CURRENT_TIMESTAMP - p_older_than)
        ORDER BY finished_at
        LIMIT p_limit
    )
    DELETE FROM app.runs r
    USING doomed d
    WHERE r.run_id = d.run_id;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

CREATE OR REPLACE FUNCTION maintenance.purge_mcp_call_events(
    p_older_than INTERVAL DEFAULT INTERVAL '90 days',
    p_limit INTEGER DEFAULT 5000
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 9) THEN
        RETURN NULL;
    END IF;

    WITH doomed AS (
        SELECT event_id
        FROM app.mcp_call_events
        WHERE created_at < (CURRENT_TIMESTAMP - p_older_than)
        ORDER BY created_at
        LIMIT p_limit
    )
    DELETE FROM app.mcp_call_events e
    USING doomed d
    WHERE e.event_id = d.event_id;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

CREATE OR REPLACE FUNCTION maintenance.purge_memory_events(
    p_older_than INTERVAL DEFAULT INTERVAL '180 days',
    p_limit INTEGER DEFAULT 5000
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 10) THEN
        RETURN NULL;
    END IF;

    WITH doomed AS (
        SELECT event_id
        FROM app.memory_events
        WHERE created_at < (CURRENT_TIMESTAMP - p_older_than)
        ORDER BY created_at
        LIMIT p_limit
    )
    DELETE FROM app.memory_events e
    USING doomed d
    WHERE e.event_id = d.event_id;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

CREATE OR REPLACE FUNCTION maintenance.purge_run_messages(
    p_older_than INTERVAL DEFAULT INTERVAL '1 day',
    p_limit INTEGER DEFAULT 5000
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 14) THEN
        RETURN NULL;
    END IF;

    -- Удаляются только терминальные строки: активная очередь не должна терять
    -- текст до доставки. Legacy-строки без `redacted_at` закрывает вторая ветка:
    -- текст терминального запуска не переживает окно retention.
    WITH doomed AS (
        SELECT m.message_id
        FROM app.run_messages m
        JOIN app.runs r ON r.run_id = m.run_id
        WHERE (
                m.redacted_at IS NOT NULL
                AND m.redacted_at < (CURRENT_TIMESTAMP - p_older_than)
              )
           OR (
                m.state <> 'queued'
                AND r.status IN ('completed', 'degraded', 'failed', 'cancelled', 'interrupted')
                AND r.finished_at IS NOT NULL
                AND r.finished_at < (CURRENT_TIMESTAMP - p_older_than)
              )
        ORDER BY COALESCE(m.redacted_at, r.finished_at)
        LIMIT p_limit
    )
    DELETE FROM app.run_messages m
    USING doomed d
    WHERE m.message_id = d.message_id;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

CREATE OR REPLACE FUNCTION maintenance.purge_revoked_api_tokens(
    p_older_than INTERVAL DEFAULT INTERVAL '30 days',
    p_limit INTEGER DEFAULT 5000
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 20) THEN
        RETURN NULL;   -- ключ 20 свободен: 4–14 → 010, 15 → 050, 16–19 → 030
    END IF;

    -- Предикат совпадает с индексом `api_tokens_purge_idx`. `COALESCE` берёт
    -- более позднюю границу: отзыв после истечения не укорачивает хранение, а
    -- активный бессрочный токен даёт NULL и под очистку не попадает.
    WITH doomed AS (
        SELECT token_id
        FROM app.api_tokens
        WHERE COALESCE(revoked_at, expires_at) < (CURRENT_TIMESTAMP - p_older_than)
        ORDER BY COALESCE(revoked_at, expires_at)
        LIMIT p_limit
    )
    DELETE FROM app.api_tokens t
    USING doomed d
    WHERE t.token_id = d.token_id;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

-- ============================================================================
-- Регистрация заданий в `pg_cron` (если расширение доступно)
-- ============================================================================

DO $$
DECLARE
    v_job_id BIGINT;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_cron') THEN
        CREATE EXTENSION IF NOT EXISTS pg_cron;

        FOR v_job_id IN
            SELECT jobid
            FROM cron.job
            WHERE jobname IN (
                'cleanup-run-events-30d',
                'cleanup-inactive-conversations-6m',
                'maintenance-prune-cron-history',
                'cleanup-memory-30d',
                'cleanup-sessions-1d',
                'cleanup-runs-180d',
                'cleanup-mcp-events-90d',
                'cleanup-memory-events-180d',
                'cleanup-password-reset-tokens-1d',
                'cleanup-deleted-conversations-30d',
                'purge-soft-deleted-conversations-7d',
                'cleanup-run-messages-1d',
                'cleanup-api-tokens-30d'
            )
        LOOP
            PERFORM cron.unschedule(v_job_id);
        END LOOP;

        -- 1) Ежедневно в 03:40 UTC — история разговоров без активности 6 месяцев
        PERFORM cron.schedule(
            'cleanup-inactive-conversations-6m',
            '40 3 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_inactive_conversations(
                    INTERVAL '6 months',
                    500
                );
            $cron$
        );

        -- 2) Ежедневно в 04:10 UTC — журнал завершённых запусков старше 30 дней
        PERFORM cron.schedule(
            'cleanup-run-events-30d',
            '10 4 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '10min';

                SELECT maintenance.purge_terminal_run_events(
                    INTERVAL '30 days',
                    5000
                );
            $cron$
        );

        -- 3) Ежедневно в 05:30 UTC — очистка журнала cron.job_run_details
        PERFORM cron.schedule(
            'maintenance-prune-cron-history',
            '30 5 * * *',
            $cron$
                SET lock_timeout = '2s';
                SET statement_timeout = '1min';

                DELETE FROM cron.job_run_details
                WHERE end_time < CURRENT_TIMESTAMP - INTERVAL '30 days';
            $cron$
        );


        -- 4) Ежедневно в 05:50 UTC — память: удалённые/истёкшие/старые superseded
        PERFORM cron.schedule(
            'cleanup-memory-30d',
            '50 5 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_expired_memories(
                    INTERVAL '30 days',
                    INTERVAL '180 days',
                    5000
                );
            $cron$
        );

        -- 5) Ежедневно в 06:10 UTC — истёкшие opaque-сессии (TTL + сутки)
        PERFORM cron.schedule(
            'cleanup-sessions-1d',
            '10 6 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_expired_sessions(
                    INTERVAL '1 day',
                    5000
                );
            $cron$
        );

        -- 6) Ежедневно в 07:10 UTC — терминальные запуски старше 180 дней
        PERFORM cron.schedule(
            'cleanup-runs-180d',
            '10 7 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '5s';
                SET statement_timeout = '15min';

                SELECT maintenance.purge_terminal_runs(
                    INTERVAL '180 days',
                    500
                );
            $cron$
        );

        -- 7) Ежедневно в 07:30 UTC — технический аудит MCP старше 90 дней
        PERFORM cron.schedule(
            'cleanup-mcp-events-90d',
            '30 7 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_mcp_call_events(
                    INTERVAL '90 days',
                    5000
                );
            $cron$
        );

        -- 8) Ежедневно в 07:50 UTC — история изменений памяти старше 180 дней
        PERFORM cron.schedule(
            'cleanup-memory-events-180d',
            '50 7 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_memory_events(
                    INTERVAL '180 days',
                    5000
                );
            $cron$
        );

        -- 9) Ежедневно в 06:20 UTC — истёкшие reset-токены (TTL + сутки)
        PERFORM cron.schedule(
            'cleanup-password-reset-tokens-1d',
            '20 6 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_expired_password_reset_tokens(
                    INTERVAL '1 day',
                    5000
                );
            $cron$
        );

        -- 10) Ежедневно в 08:10 UTC — tombstone удалённых разговоров старше 30 дней
        PERFORM cron.schedule(
            'cleanup-deleted-conversations-30d',
            '10 8 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_deleted_conversations(
                    INTERVAL '30 days',
                    5000
                );
            $cron$
        );

        -- 11) Ежедневно в 08:20 UTC — физическая очистка чатов, удалённых 7 дней назад
        PERFORM cron.schedule(
            'purge-soft-deleted-conversations-7d',
            '20 8 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_soft_deleted_conversations(
                    INTERVAL '7 days',
                    500
                );
            $cron$
        );

        -- 12) Ежедневно в 08:30 UTC — строки очереди через сутки после redaction
        PERFORM cron.schedule(
            'cleanup-run-messages-1d',
            '30 8 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_run_messages(
                    INTERVAL '1 day',
                    5000
                );
            $cron$
        );

        -- 13) Ежедневно в 08:40 UTC — отозванные/истёкшие CLI-токены старше 30 дней
        PERFORM cron.schedule(
            'cleanup-api-tokens-30d',
            '40 8 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_revoked_api_tokens(
                    INTERVAL '30 days',
                    5000
                );
            $cron$
        );

        RAISE NOTICE 'pg_cron jobs registered: cleanup-inactive-conversations-6m, cleanup-run-events-30d, maintenance-prune-cron-history, cleanup-memory-30d, cleanup-sessions-1d, cleanup-runs-180d, cleanup-mcp-events-90d, cleanup-memory-events-180d, cleanup-password-reset-tokens-1d, cleanup-deleted-conversations-30d, purge-soft-deleted-conversations-7d, cleanup-run-messages-1d, cleanup-api-tokens-30d';
    ELSE
        RAISE NOTICE 'Extension pg_cron is not installed; maintenance functions are ready for manual execution.';
    END IF;
EXCEPTION
    WHEN insufficient_privilege OR undefined_file OR feature_not_supported THEN
        RAISE NOTICE 'pg_cron cannot be initialized in current environment; maintenance functions are ready for direct invocation.';
END $$;
