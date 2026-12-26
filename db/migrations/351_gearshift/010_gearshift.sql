-- CognitiveGearshift: запрошенный выбор пользователя отделён от resolved-модели
-- и уровня reasoning, а активная передача фиксируется машиной передач.
-- Пустые requested_* наследуют ранее сохранённые model/reasoning (backfill).

ALTER TABLE app.runs
    ADD COLUMN IF NOT EXISTS requested_model TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS requested_reasoning TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS gearshift_gear TEXT NOT NULL DEFAULT '';

ALTER TABLE app.runs
    DROP CONSTRAINT IF EXISTS runs_gearshift_gear_check;
ALTER TABLE app.runs
    ADD CONSTRAINT runs_gearshift_gear_check
    CHECK (gearshift_gear IN ('', 'low', 'standard', 'high'));

UPDATE app.runs
   SET requested_model = model
 WHERE requested_model = ''
   AND model <> '';

UPDATE app.runs
   SET requested_reasoning = reasoning
 WHERE requested_reasoning = ''
   AND reasoning <> '';

COMMENT ON COLUMN app.runs.requested_model IS
    'Запрошенная пользователем модель до резолва: auto для auto/best либо явный идентификатор.';
COMMENT ON COLUMN app.runs.requested_reasoning IS
    'Запрошенный пользователем reasoning до резолва: auto или явный уровень.';
COMMENT ON COLUMN app.runs.gearshift_gear IS
    'Активная передача CognitiveGearshift на старте: low/standard/high либо пусто (не активна).';
