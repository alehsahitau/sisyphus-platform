-- ============================================================================
-- Degraded-статус запуска (аудит harness, P0-3: «деградация не равна успеху»).
--
-- Когда срабатывает предохранитель (`ModelCallLimitMiddleware` → jump_to=end,
-- `ToolCallLimitMiddleware` блокирует лишние вызовы), граф завершается штатно.
-- До этой миграции такой запуск записывался как `completed`, и UI не мог отличить
-- усечённый ответ от полного. Теперь допустим явный статус `degraded`.
-- ============================================================================

ALTER TABLE app.runs
    DROP CONSTRAINT IF EXISTS runs_status_check;

ALTER TABLE app.runs
    ADD CONSTRAINT runs_status_check CHECK (
        status IN (
            'accepted',
            'running',
            'awaiting_decision',
            'completed',
            'degraded',
            'failed',
            'cancelled',
            'interrupted'
        )
    );
