-- Удаление дублирующего индекса после замера нагрузки.
--
-- `app.memories_current_idx` дублировал `memories_active_slot_uniq` по рабочим
-- слотам: активные слоты всегда имеют непустой `slot_key` и покрываются
-- частичным unique-индексом.

DROP INDEX IF EXISTS app.memories_current_idx;
