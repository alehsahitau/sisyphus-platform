-- Retention чекпоинтов LangGraph.
--
-- Политика: чекпоинты старше 6 месяцев удаляются целым тредом, если у него
-- нет активного запуска. Срок совпадает с retention разговора: продолжение
-- старого чата создаёт свежий чекпоинт и сохраняет тред. Частичное удаление
-- чекпоинтов запрещено: цепочка DeltaChannel и checkpoint_ns требует
-- согласованного удаления.
-- Чекпоинты не имеют исходной метки времени, поэтому колонка created_at
-- добавлена миграцией и отсчитывает срок с момента её появления.
-- Занятый advisory-lock даёт NULL (функция не выполнялась), а 0/N — число
-- удалённых строк. Ключи `(72401, 18–19)` не пересекаются с `010_retention.sql`.

-- ============================================================================
-- 1) Чекпоинты LangGraph: старше 6 месяцев, удаляются целым тредом
-- ============================================================================

CREATE OR REPLACE FUNCTION maintenance.purge_old_checkpoints(
    p_older_than INTERVAL DEFAULT INTERVAL '6 months',
    p_limit INTEGER DEFAULT 2000
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, langgraph, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
    v_count INTEGER := 0;
    v_schema TEXT;
    v_threads TEXT[];
BEGIN
    IF p_older_than IS NULL
       OR p_older_than <= INTERVAL '0'
       OR p_limit IS NULL
       OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive retention interval and limit';
    END IF;

    IF NOT pg_try_advisory_xact_lock(72401, 18) THEN
        RETURN NULL;
    END IF;

    -- `public` — только для БД, где 040 ещё не применён: копия не должна
    -- расти без retention и хранить PII. На чистой схеме её нет.
    FOREACH v_schema IN ARRAY ARRAY['langgraph', 'public'] LOOP
        IF to_regclass(format('%I.checkpoints', v_schema)) IS NULL THEN
            CONTINUE;
        END IF;
        -- Копия могла быть создана до миграции, добавившей created_at.
        IF NOT EXISTS (
            SELECT 1
              FROM pg_attribute
             WHERE attrelid = to_regclass(format('%I.checkpoints', v_schema))
               AND attname = 'created_at'
               AND NOT attisdropped
        ) THEN
            CONTINUE;
        END IF;

        -- Единица retention — thread целиком. Группировка по (thread_id,
        -- checkpoint_ns) удаляла бы namespace с другим возрастом частично и
        -- оставляла несогласованную цепочку. Thread с активным запуском и thread
        -- с created_at IS NULL (строки до миграции) сохраняются.
        EXECUTE format($f$
            SELECT array_agg(doomed.thread_id)
              FROM (
                  SELECT c.thread_id
                    FROM %I.checkpoints c
                   GROUP BY c.thread_id
                  HAVING COUNT(*) FILTER (WHERE c.created_at IS NULL) = 0
                     AND MAX(c.created_at) < (CURRENT_TIMESTAMP - $1)
                     AND NOT EXISTS (
                         SELECT 1
                           FROM app.runs r
                          WHERE r.thread_id = c.thread_id
                            AND r.status IN ('accepted', 'running', 'awaiting_decision')
                     )
                   ORDER BY MAX(c.created_at)
                   LIMIT $2
              ) AS doomed
        $f$, v_schema) INTO v_threads USING p_older_than, p_limit;

        IF v_threads IS NULL OR cardinality(v_threads) = 0 THEN
            CONTINUE;
        END IF;

        EXECUTE format('DELETE FROM %I.checkpoints c WHERE c.thread_id = ANY($1)', v_schema)
            USING v_threads;
        GET DIAGNOSTICS v_count = ROW_COUNT;
        v_deleted := v_deleted + v_count;

        IF to_regclass(format('%I.checkpoint_writes', v_schema)) IS NOT NULL THEN
            EXECUTE format('DELETE FROM %I.checkpoint_writes w WHERE w.thread_id = ANY($1)', v_schema)
                USING v_threads;
            GET DIAGNOSTICS v_count = ROW_COUNT;
            v_deleted := v_deleted + v_count;
        END IF;

        IF to_regclass(format('%I.checkpoint_blobs', v_schema)) IS NOT NULL THEN
            EXECUTE format('DELETE FROM %I.checkpoint_blobs b WHERE b.thread_id = ANY($1)', v_schema)
                USING v_threads;
            GET DIAGNOSTICS v_count = ROW_COUNT;
            v_deleted := v_deleted + v_count;
        END IF;
    END LOOP;

    RETURN v_deleted;
END;
$$;

-- ============================================================================
-- 2) Сироты checkpoint_writes/blobs без родительского checkpoints
-- ============================================================================

CREATE OR REPLACE FUNCTION maintenance.purge_orphan_checkpoint_rows(
    p_limit INTEGER DEFAULT 5000
)
RETURNS INTEGER
LANGUAGE plpgsql
SET search_path = pg_catalog, langgraph, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_deleted INTEGER := 0;
    v_count INTEGER := 0;
    v_schema TEXT;
BEGIN
    -- p_limit ограничивает каждую таблицу в каждой схеме отдельно: это батч
    -- одного DELETE, а не общий потолок за вызов.
    IF p_limit IS NULL OR p_limit <= 0 THEN
        RAISE EXCEPTION 'Expected a positive limit';
    END IF;

    -- Отдельный ключ: sweep не должен ждать retention чекпоинтов и наоборот.
    IF NOT pg_try_advisory_xact_lock(72401, 19) THEN
        RETURN NULL;
    END IF;

    FOREACH v_schema IN ARRAY ARRAY['langgraph', 'public'] LOOP
        IF to_regclass(format('%I.checkpoints', v_schema)) IS NULL THEN
            CONTINUE;
        END IF;

        IF to_regclass(format('%I.checkpoint_writes', v_schema)) IS NOT NULL THEN
            EXECUTE format($f$
                WITH doomed AS (
                    SELECT w.ctid AS row_ref
                      FROM %I.checkpoint_writes w
                     WHERE NOT EXISTS (
                         SELECT 1 FROM %I.checkpoints c
                          WHERE c.thread_id = w.thread_id
                            AND c.checkpoint_ns = w.checkpoint_ns
                     )
                     LIMIT $1
                )
                DELETE FROM %I.checkpoint_writes w
                 USING doomed d
                 WHERE w.ctid = d.row_ref
            $f$, v_schema, v_schema, v_schema) USING p_limit;
            GET DIAGNOSTICS v_count = ROW_COUNT;
            v_deleted := v_deleted + v_count;
        END IF;

        IF to_regclass(format('%I.checkpoint_blobs', v_schema)) IS NOT NULL THEN
            EXECUTE format($f$
                WITH doomed AS (
                    SELECT b.ctid AS row_ref
                      FROM %I.checkpoint_blobs b
                     WHERE NOT EXISTS (
                         SELECT 1 FROM %I.checkpoints c
                          WHERE c.thread_id = b.thread_id
                            AND c.checkpoint_ns = b.checkpoint_ns
                     )
                     LIMIT $1
                )
                DELETE FROM %I.checkpoint_blobs b
                 USING doomed d
                 WHERE b.ctid = d.row_ref
            $f$, v_schema, v_schema, v_schema) USING p_limit;
            GET DIAGNOSTICS v_count = ROW_COUNT;
            v_deleted := v_deleted + v_count;
        END IF;
    END LOOP;

    RETURN v_deleted;
END;
$$;

-- ============================================================================
-- Регистрация в pg_cron (если расширение доступно)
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
                'cleanup-checkpoints-90d',
                'cleanup-checkpoints-6m',
                'cleanup-checkpoint-orphans'
            )
        LOOP
            PERFORM cron.unschedule(v_job_id);
        END LOOP;

        PERFORM cron.schedule(
            'cleanup-checkpoints-6m',
            '20 5 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '10min';

                SELECT maintenance.purge_old_checkpoints(INTERVAL '6 months', 2000);
            $cron$
        );

        PERFORM cron.schedule(
            'cleanup-checkpoint-orphans',
            '30 5 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_orphan_checkpoint_rows(5000);
            $cron$
        );

        RAISE NOTICE 'pg_cron jobs registered: cleanup-checkpoints-6m, cleanup-checkpoint-orphans';
    ELSE
        RAISE NOTICE 'Extension pg_cron is not installed; version/checkpoint retention is ready for manual execution.';
    END IF;
EXCEPTION
    WHEN insufficient_privilege OR undefined_file OR feature_not_supported THEN
        RAISE NOTICE 'pg_cron cannot be initialized; retention functions are ready for direct invocation.';
END $$;
