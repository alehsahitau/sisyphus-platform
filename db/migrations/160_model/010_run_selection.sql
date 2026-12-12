-- ============================================================================
-- Выбор модели на запуске.
--
-- Почему в `app.runs`, а не в `app.run_inputs`:
--   * выбор нужен worker'у до чтения входа и обязан пережить claim и HITL-паузу;
--   * это операционные метаданные запуска, а не PII-ход, поэтому они не
--     удаляются вместе с `app.run_inputs` после терминального статуса;
--   * `provider`/`model` уже попадают в `app.run_metrics` из терминального
--     payload, здесь фиксируется исходный выбор пользователя.
--
-- Пустые значения означают «провайдер и модель по умолчанию из конфига».
-- ============================================================================

ALTER TABLE app.runs
    ADD COLUMN IF NOT EXISTS provider TEXT;

ALTER TABLE app.runs
    ADD COLUMN IF NOT EXISTS model TEXT;

ALTER TABLE app.runs
    ADD COLUMN IF NOT EXISTS reasoning TEXT;

COMMENT ON COLUMN app.runs.provider IS
    'Имя профиля провайдера, выбранного пользователем; пусто — провайдер по умолчанию.';

COMMENT ON COLUMN app.runs.model IS
    'Идентификатор модели, выбранной пользователем; пусто — модель профиля.';

COMMENT ON COLUMN app.runs.reasoning IS
    'Уровень reasoning из клиентского пикера; пусто — значение профиля.';
