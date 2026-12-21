-- Частичные индексы фоновых sweep'ов: TTL подтверждений идёт по pending
-- предложениям и awaiting_decision запускам, не сканируя терминальный хвост.

CREATE INDEX IF NOT EXISTS proposals_pending_created_idx
    ON app.proposals (created_at)
    WHERE status = 'pending';

COMMENT ON INDEX app.proposals_pending_created_idx IS
    'TTL/HITL-expire: выборка pending-предложений по возрасту.';

CREATE INDEX IF NOT EXISTS proposals_pending_run_idx
    ON app.proposals (run_id)
    WHERE status = 'pending';

COMMENT ON INDEX app.proposals_pending_run_idx IS
    'Проверка pending-предложений набора запусков одним запросом.';

CREATE INDEX IF NOT EXISTS runs_awaiting_updated_idx
    ON app.runs (updated_at)
    WHERE status = 'awaiting_decision';

COMMENT ON INDEX app.runs_awaiting_updated_idx IS
    'TTL паузы HITL: ожидающие решения запуски с истёкшим updated_at.';
