-- Индекс для retention журнала запусков (Q8).
--
-- `maintenance.purge_terminal_run_events` выбирает завершённые запуски по
-- `finished_at < NOW() - interval`; без индекса это seq scan по `app.runs`
-- на каждой ночной очистке.

CREATE INDEX IF NOT EXISTS runs_finished_at_idx
    ON app.runs (finished_at)
    WHERE finished_at IS NOT NULL;
