-- ============================================================================
-- Жизненный цикл запусков (S3/S4, после durable worker):
--   * `cancel_requested_at` — durable запрос отмены: worker/исполнитель проверяет
--     флаг кооперативно и завершает run статусом `cancelled`;
--   * Q1 — один активный run на разговор: частичный уникальный индекс;
--   * proposals «зависших» запусков переводятся в `expired`, чтобы их нельзя было
--     подтвердить после отмены/прерывания.
-- ============================================================================

ALTER TABLE app.runs ADD COLUMN IF NOT EXISTS cancel_requested_at TIMESTAMPTZ;

COMMENT ON COLUMN app.runs.cancel_requested_at IS
    'Момент запроса отмены; исполнение останавливается кооперативно (worker/UI).';

-- Перед созданием уникального индекса чиним уже накопившиеся дубли: оставляем
-- самый новый активный запуск, остальные помечаем `interrupted` и гасим proposals.
WITH ranked AS (
    SELECT run_id,
           row_number() OVER (
               PARTITION BY conversation_id
               ORDER BY created_at DESC, run_id DESC
           ) AS rn
      FROM app.runs
     WHERE status IN ('accepted', 'running', 'awaiting_decision')
),
superseded AS (
    UPDATE app.runs AS r
       SET status = 'interrupted',
           error_code = 'superseded',
           error_message = 'Запуск вытеснен более новым активным запуском разговора.',
           updated_at = NOW(),
           finished_at = NOW(),
           leased_by = NULL,
           lease_expires_at = NULL,
           resume_payload = NULL
      FROM ranked
     WHERE r.run_id = ranked.run_id AND ranked.rn > 1
    RETURNING r.run_id
)
UPDATE app.proposals AS p
   SET status = 'expired', updated_at = NOW()
  FROM superseded
 WHERE p.run_id = superseded.run_id AND p.status = 'pending';

CREATE UNIQUE INDEX IF NOT EXISTS runs_conversation_active_uniq
    ON app.runs (conversation_id)
    WHERE status IN ('accepted', 'running', 'awaiting_decision');
