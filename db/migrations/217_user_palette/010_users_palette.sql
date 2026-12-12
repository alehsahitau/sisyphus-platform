-- Выбранная пользователем схема оформления: `app.users.palette`.
--
-- Имя схемы — из `config/ui.toml` (`[palettes.<имя>]`), а не из БД: список
-- допустимых значений меняется вместе с поставкой, и CHECK пришлось бы
-- мигрировать на каждую новую палитру. NULL означает «схема поставки»,
-- поэтому дефолт не дублирует `default_palette` в схеме БД.
ALTER TABLE app.users
    ADD COLUMN IF NOT EXISTS palette TEXT;

COMMENT ON COLUMN app.users.palette IS
    'Схема оформления профиля (`[palettes.*]` в config/ui.toml); NULL — схема поставки.';
