/* Retention уведомлений: 30 дней, как у журнала событий запуска.
 *
 * Уведомление — транспорт: оно ссылается на артефакт и не обязано переживать
 * его. Отдельного tombstone нет, поэтому просроченные строки удаляются пачкой.
 * Занятый advisory-lock даёт NULL (функция не выполнялась), а 0/N — число
 * удалённых строк.
 */

CREATE OR REPLACE FUNCTION maintenance.purge_expired_notifications(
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

    IF NOT pg_try_advisory_xact_lock(72401, 15) THEN
        RETURN NULL;
    END IF;

    WITH doomed AS (
        SELECT notification_id
        FROM app.notifications
        WHERE created_at < (CURRENT_TIMESTAMP - p_older_than)
        ORDER BY created_at
        LIMIT p_limit
    )
    DELETE FROM app.notifications n
    USING doomed d
    WHERE n.notification_id = d.notification_id;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_cron') THEN
        PERFORM cron.unschedule(jobid)
        FROM cron.job
        WHERE jobname IN ('cleanup-notifications-30d');

        PERFORM cron.schedule(
            'cleanup-notifications-30d',
            '30 8 * * *',
            $cron$
                SET timezone = 'UTC';
                SET lock_timeout = '2s';
                SET statement_timeout = '5min';

                SELECT maintenance.purge_expired_notifications(
                    INTERVAL '30 days',
                    5000
                );
            $cron$
        );

        RAISE NOTICE 'pg_cron jobs registered: cleanup-notifications-30d';
    ELSE
        RAISE NOTICE 'Extension pg_cron is not installed; purge_expired_notifications is ready for manual execution.';
    END IF;
EXCEPTION
    WHEN insufficient_privilege OR undefined_file OR feature_not_supported THEN
        RAISE NOTICE 'pg_cron cannot be initialized in current environment; purge_expired_notifications is ready for direct invocation.';
END $$;
