-- Read-only срез отставания retention: число подходящих строк и возраст самой
-- старой. Условия и интервалы совпадают с purge_* из 010/030/050; функция
-- ничего не удаляет и не берёт advisory-lock. Единица checkpoints_threads —
-- тред, а не строка; у сирот checkpoint_* возраста нет по определению.

CREATE OR REPLACE FUNCTION maintenance.retention_lag()
RETURNS TABLE (
    zone TEXT,
    eligible_count BIGINT,
    oldest_eligible_at TIMESTAMPTZ,
    lag_seconds BIGINT
)
LANGUAGE plpgsql
STABLE
SET search_path = pg_catalog, public, app, maintenance
SET timezone = 'UTC'
AS $$
DECLARE
    v_now TIMESTAMPTZ := CURRENT_TIMESTAMP;
    v_schema TEXT;
    v_count BIGINT;
    v_oldest TIMESTAMPTZ;
    v_total BIGINT := 0;
    v_earliest TIMESTAMPTZ;
BEGIN
    RETURN QUERY
    WITH zones AS (
        SELECT
            'run_events'::TEXT AS zone,
            COUNT(*)::BIGINT AS eligible_count,
            MIN(r.finished_at) AS oldest_eligible_at
        FROM app.run_events e
        JOIN app.runs r ON r.run_id = e.run_id
        WHERE r.status IN ('completed', 'degraded', 'failed', 'cancelled', 'interrupted')
          AND r.finished_at IS NOT NULL
          AND r.finished_at < (v_now - INTERVAL '30 days')
        UNION ALL
        SELECT
            'inactive_conversations'::TEXT,
            COUNT(*)::BIGINT,
            MIN(c.updated_at)
        FROM app.conversations c
        WHERE c.updated_at < (v_now - INTERVAL '6 months')
          AND c.conversation_kind = 'chat'
          AND NOT EXISTS (
              SELECT 1
              FROM app.runs r
              WHERE r.conversation_id = c.conversation_id
                AND r.status IN ('accepted', 'running', 'awaiting_decision')
          )
        UNION ALL
        SELECT
            'deleted_conversations'::TEXT,
            COUNT(*)::BIGINT,
            MIN(t.deleted_at)
        FROM app.deleted_conversations t
        WHERE t.deleted_at < (v_now - INTERVAL '30 days')
        UNION ALL
        SELECT
            'soft_deleted_conversations'::TEXT,
            COUNT(*)::BIGINT,
            MIN(c.deleted_at)
        FROM app.conversations c
        WHERE c.deleted_at IS NOT NULL
          AND c.deleted_at < (v_now - INTERVAL '7 days')
        UNION ALL
        SELECT
            'sessions'::TEXT,
            COUNT(*)::BIGINT,
            MIN(s.expires_at)
        FROM app.sessions s
        WHERE s.expires_at < (v_now - INTERVAL '1 day')
        UNION ALL
        SELECT
            'password_reset_tokens'::TEXT,
            COUNT(*)::BIGINT,
            MIN(t.expires_at)
        FROM app.password_reset_tokens t
        WHERE t.expires_at < (v_now - INTERVAL '1 day')
        UNION ALL
        SELECT
            'memories'::TEXT,
            COUNT(*)::BIGINT,
            MIN(CASE
                WHEN m.deleted_at IS NOT NULL AND m.deleted_at < (v_now - INTERVAL '30 days')
                    THEN m.deleted_at
                WHEN m.status = 'expired' AND m.expires_at IS NOT NULL
                     AND m.expires_at < (v_now - INTERVAL '30 days')
                    THEN m.expires_at
                WHEN m.status = 'superseded' AND m.created_at < (v_now - INTERVAL '180 days')
                    THEN m.created_at
            END)
        FROM app.memories m
        WHERE (m.deleted_at IS NOT NULL AND m.deleted_at < (v_now - INTERVAL '30 days'))
           OR (m.status = 'expired' AND m.expires_at IS NOT NULL
               AND m.expires_at < (v_now - INTERVAL '30 days'))
           OR (m.status = 'superseded' AND m.created_at < (v_now - INTERVAL '180 days'))
        UNION ALL
        SELECT
            'memory_suppressions'::TEXT,
            COUNT(*)::BIGINT,
            MIN(s.expires_at)
        FROM app.memory_suppressions s
        WHERE s.expires_at <= v_now
        UNION ALL
        SELECT
            'memory_jobs'::TEXT,
            COUNT(*)::BIGINT,
            MIN(j.updated_at)
        FROM app.memory_jobs j
        WHERE j.status IN ('completed', 'discarded', 'failed')
          AND j.updated_at < (v_now - INTERVAL '30 days')
        UNION ALL
        SELECT
            'terminal_runs'::TEXT,
            COUNT(*)::BIGINT,
            MIN(r.finished_at)
        FROM app.runs r
        WHERE r.status IN ('completed', 'degraded', 'failed', 'cancelled', 'interrupted')
          AND r.finished_at IS NOT NULL
          AND r.finished_at < (v_now - INTERVAL '180 days')
        UNION ALL
        SELECT
            'mcp_call_events'::TEXT,
            COUNT(*)::BIGINT,
            MIN(e.created_at)
        FROM app.mcp_call_events e
        WHERE e.created_at < (v_now - INTERVAL '90 days')
        UNION ALL
        SELECT
            'memory_events'::TEXT,
            COUNT(*)::BIGINT,
            MIN(e.created_at)
        FROM app.memory_events e
        WHERE e.created_at < (v_now - INTERVAL '180 days')
        UNION ALL
        SELECT
            'run_messages'::TEXT,
            COUNT(*)::BIGINT,
            MIN(COALESCE(m.redacted_at, r.finished_at))
        FROM app.run_messages m
        JOIN app.runs r ON r.run_id = m.run_id
        WHERE (
                m.redacted_at IS NOT NULL
                AND m.redacted_at < (v_now - INTERVAL '1 day')
              )
           OR (
                m.state <> 'queued'
                AND r.status IN ('completed', 'degraded', 'failed', 'cancelled', 'interrupted')
                AND r.finished_at IS NOT NULL
                AND r.finished_at < (v_now - INTERVAL '1 day')
              )
        UNION ALL
        SELECT
            'revoked_api_tokens'::TEXT,
            COUNT(*)::BIGINT,
            MIN(COALESCE(t.revoked_at, t.expires_at))
        FROM app.api_tokens t
        WHERE COALESCE(t.revoked_at, t.expires_at) < (v_now - INTERVAL '30 days')
        UNION ALL
        SELECT
            'notifications'::TEXT,
            COUNT(*)::BIGINT,
            MIN(n.created_at)
        FROM app.notifications n
        WHERE n.created_at < (v_now - INTERVAL '30 days')
    )
    SELECT
        z.zone,
        z.eligible_count,
        z.oldest_eligible_at,
        CASE
            WHEN z.oldest_eligible_at IS NULL THEN NULL::BIGINT
            ELSE EXTRACT(EPOCH FROM (v_now - z.oldest_eligible_at))::BIGINT
        END
    FROM zones z;

    FOREACH v_schema IN ARRAY ARRAY['langgraph', 'public'] LOOP
        IF to_regclass(format('%I.checkpoints', v_schema)) IS NULL THEN
            CONTINUE;
        END IF;
        IF NOT EXISTS (
            SELECT 1
            FROM pg_attribute
            WHERE attrelid = to_regclass(format('%I.checkpoints', v_schema))
              AND attname = 'created_at'
              AND NOT attisdropped
        ) THEN
            CONTINUE;
        END IF;

        EXECUTE format($f$
            SELECT COUNT(*)::BIGINT, MIN(eligible.thread_created_at)
            FROM (
                SELECT c.thread_id, MAX(c.created_at) AS thread_created_at
                FROM %I.checkpoints c
                GROUP BY c.thread_id
                HAVING COUNT(*) FILTER (WHERE c.created_at IS NULL) = 0
                   AND MAX(c.created_at) < ($1::TIMESTAMPTZ - INTERVAL '6 months')
                   AND NOT EXISTS (
                       SELECT 1
                       FROM app.runs r
                       WHERE r.thread_id = c.thread_id
                         AND r.status IN ('accepted', 'running', 'awaiting_decision')
                   )
            ) AS eligible
        $f$, v_schema) INTO v_count, v_oldest USING v_now;

        v_total := v_total + COALESCE(v_count, 0);
        IF v_oldest IS NOT NULL AND (v_earliest IS NULL OR v_oldest < v_earliest) THEN
            v_earliest := v_oldest;
        END IF;
    END LOOP;

    RETURN QUERY
    SELECT
        'checkpoints_threads'::TEXT,
        v_total,
        v_earliest,
        CASE
            WHEN v_earliest IS NULL THEN NULL::BIGINT
            ELSE EXTRACT(EPOCH FROM (v_now - v_earliest))::BIGINT
        END;

    v_total := 0;
    FOREACH v_schema IN ARRAY ARRAY['langgraph', 'public'] LOOP
        IF to_regclass(format('%I.checkpoints', v_schema)) IS NULL THEN
            CONTINUE;
        END IF;

        IF to_regclass(format('%I.checkpoint_writes', v_schema)) IS NOT NULL THEN
            EXECUTE format($f$
                SELECT COUNT(*)::BIGINT
                FROM %I.checkpoint_writes w
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM %I.checkpoints c
                    WHERE c.thread_id = w.thread_id
                      AND c.checkpoint_ns = w.checkpoint_ns
                )
            $f$, v_schema, v_schema) INTO v_count;
            v_total := v_total + COALESCE(v_count, 0);
        END IF;

        IF to_regclass(format('%I.checkpoint_blobs', v_schema)) IS NOT NULL THEN
            EXECUTE format($f$
                SELECT COUNT(*)::BIGINT
                FROM %I.checkpoint_blobs b
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM %I.checkpoints c
                    WHERE c.thread_id = b.thread_id
                      AND c.checkpoint_ns = b.checkpoint_ns
                )
            $f$, v_schema, v_schema) INTO v_count;
            v_total := v_total + COALESCE(v_count, 0);
        END IF;
    END LOOP;

    RETURN QUERY
    SELECT 'checkpoint_orphan_rows'::TEXT, v_total, NULL::TIMESTAMPTZ, NULL::BIGINT;
END;
$$;
