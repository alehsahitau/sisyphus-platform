-- Lease memory jobs: running-job без активного lease считается брошенным.
--
-- Без lease `list_pending` возвращал running вечно, а захват зависел только от
-- совпадения `updated_at`: после падения процесса job мог не переоткрыться.
-- `failed` job для того же сегмента теперь переоткрывается на уровне enqueue.

ALTER TABLE app.memory_jobs
    ADD COLUMN IF NOT EXISTS lease_until TIMESTAMPTZ;

UPDATE app.memory_jobs
   SET lease_until = updated_at + INTERVAL '10 minutes'
 WHERE status = 'running'
   AND lease_until IS NULL;

COMMENT ON COLUMN app.memory_jobs.lease_until IS
    'Срок lease исполняющего процесса; NULL для pending/completed/failed.';

CREATE INDEX IF NOT EXISTS memory_jobs_lease_idx
    ON app.memory_jobs (status, lease_until, created_at)
    WHERE status IN ('pending', 'running');
