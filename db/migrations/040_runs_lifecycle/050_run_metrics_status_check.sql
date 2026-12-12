-- Статус метрики совпадает с терминальным статусом запуска: CHECK не даёт
-- записать опечатку и разойтись с `app.runs.status`.
--
-- Ограничение повторно применяется при `db-setup` (миграции идемпотентны).

ALTER TABLE app.run_metrics
    DROP CONSTRAINT IF EXISTS run_metrics_status_check;

ALTER TABLE app.run_metrics
    ADD CONSTRAINT run_metrics_status_check CHECK (
        status IN (
            'completed',
            'degraded',
            'failed',
            'cancelled',
            'interrupted'
        )
    );
