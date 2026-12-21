-- Удаление дублирующего индекса после замера нагрузки.
--
-- `app.memories_current_idx` дублировал `memories_active_slot_uniq` по рабочим
-- слотам: активные слоты всегда имеют непустой `slot_key` и покрываются
-- частичным unique-индексом. `app.cv_versions_user_idx` в платформенной схеме
-- отсутствует, поэтому DROP IF EXISTS остаётся безопасным no-op.

DROP INDEX IF EXISTS app.cv_versions_user_idx;
DROP INDEX IF EXISTS app.memories_current_idx;
