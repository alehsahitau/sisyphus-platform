-- ============================================================================
-- Ссылки Secret Vault в durable-входе запуска.
--
-- Запуск больше не хранит сырые ключи в `app.run_inputs`: колонка `secret_refs`
-- содержит только непрозрачные ссылки (`secret_id`, `scope`, `binding_key`).
-- Значения остаются в `app.user_secrets` под конвертом; worker разрешает их
-- повторно с проверкой владельца и отзыва. Legacy-колонка `secrets` удаляется.
-- ============================================================================

ALTER TABLE app.run_inputs
    ADD COLUMN IF NOT EXISTS secret_refs JSONB;

ALTER TABLE app.run_inputs
    DROP CONSTRAINT IF EXISTS run_inputs_secret_refs_array_check;
ALTER TABLE app.run_inputs
    ADD CONSTRAINT run_inputs_secret_refs_array_check
    CHECK (secret_refs IS NULL OR jsonb_typeof(secret_refs) = 'array');

COMMENT ON COLUMN app.run_inputs.secret_refs IS
    'Непрозрачные ссылки Secret Vault (secret_id, scope, binding_key); значений ключей нет.';

ALTER TABLE app.run_inputs
    DROP COLUMN IF EXISTS secrets;
