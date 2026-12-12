-- ============================================================================
-- Индекс для лимита активных запусков пользователя.
--
-- `list_claimable` считает running-runs по user_id на каждого кандидата; без
-- индекса это коррелированный scan. Partial index меньше полного composite.
-- ============================================================================

CREATE INDEX IF NOT EXISTS runs_user_running_idx
    ON app.runs (user_id)
    WHERE status = 'running';

COMMENT ON INDEX app.runs_user_running_idx IS
    'Лимит max_active_runs_per_user: count running по user_id в claimable.';
