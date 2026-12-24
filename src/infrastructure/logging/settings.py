"""Конфигурация логирования.

Клиент конфигурации на базе `BaseAppConfig` (`LoggingConfig`). Файла
`config/logging.toml` намеренно нет: все значения — дефолты класса, а файл из
одних дефолтов замораживал бы их и валил контракт каталога. Настройка задаётся
окружением процесса или dotenv-файлами стенда.

Префикс `LOG_` выбран так, чтобы исторические переменные окружения продолжали
работать без отдельной обработки:

    LOG_LEVEL=DEBUG      -> поле `level`
    LOG_FORMAT=json      -> поле `format`
    LOG_NAME=sisyphus    -> поле `name`

Структурный список `JsonFormatter.RESERVED` в конфиг не вынесен: это перечень
внутренних атрибутов `logging.LogRecord`, он привязан к версии stdlib, а не к
окружению.

Example:
    ```python
    from src.infrastructure.logging.settings import LoggingConfig

    config = LoggingConfig.load()
    config.resolve_level()  # уровень с учётом LOG_LEVEL и профиля запуска
    ```
"""

from __future__ import annotations

import logging
from typing import ClassVar, Literal

from pydantic import field_validator

from src.infrastructure.config.app_config import BaseAppConfig, Environment, detect_profile

#: Режим выбора формата вывода: `auto` решает по профилю запуска.
type LogFormatMode = Literal['auto', 'text', 'json']


class LoggingConfig(BaseAppConfig):
    """Конфиг логгера приложения.

    Attributes:
        name: Выводимое имя корневого логгера; дочерние получают префикс `<name>.`.
        level: Явный уровень (`DEBUG`, `20`, ...). Пусто — решают профиль и `default_level`.
        format: Режим формата: `auto` | `text` | `json`.
        debug_profiles: Профили, в которых включён DEBUG и текстовый формат.
        default_level: Уровень для профилей вне `debug_profiles`.
        text_format: Шаблон человекочитаемого вывода.
        text_date_format: Формат времени человекочитаемого вывода.
        noisy_loggers: Логгеры сторонних библиотек, которым поднимается порог.
        noisy_level: Уровень для шумных логгеров.
        mask: Включить фильтр маскирования секретов и PII.
    """

    model_config = BaseAppConfig.build_config(env_prefix='LOG_')

    config_files: ClassVar[tuple[str, ...]] = ()

    name: str = 'sisyphus'
    level: str = ''
    format: LogFormatMode = 'auto'
    debug_profiles: frozenset[str] = frozenset({Environment.LOCAL.value})
    default_level: str = 'INFO'
    text_format: str = '%(asctime)s | %(levelname)-8s | %(name)s | %(message)s'
    text_date_format: str = '%Y-%m-%d %H:%M:%S'
    noisy_loggers: tuple[str, ...] = (
        'httpx',
        'httpcore',
        'asyncio',
        'urllib3',
        'sqlalchemy.engine.Engine',
        'uvicorn.access',
        'watchfiles',
        'multipart',
    )
    noisy_level: str = 'WARNING'
    mask: bool = True

    @field_validator('level', 'default_level', 'noisy_level', mode='before')
    @classmethod
    def _normalize_level(cls, value: object) -> object:
        """Привести имя уровня к верхнему регистру.

        Args:
            value: Сырое значение из источника конфигурации.

        Returns:
            Нормализованное имя либо исходное значение.
        """
        return value.strip().upper() if isinstance(value, str) else value

    @staticmethod
    def parse_level(value: int | str) -> int:
        """Преобразовать имя или число в числовой уровень логирования.

        Args:
            value: Число либо имя уровня (`'WARNING'`).

        Returns:
            Числовой уровень.

        Raises:
            ValueError: Если имя уровня не распознано.
        """
        if isinstance(value, int):
            return value
        if value.isdigit():
            return int(value)
        resolved = logging.getLevelNamesMapping().get(value.strip().upper())
        if resolved is None:
            raise ValueError(f'Неизвестный уровень логирования: {value!r}')
        return resolved

    def resolve_level(self, explicit: int | str | None = None) -> int:
        """Определить уровень логирования.

        Порядок: аргумент вызова -> `level` (в т.ч. из `LOG_LEVEL`) ->
        DEBUG для `debug_profiles` -> `default_level`.

        Args:
            explicit: Явный уровень, переданный в `setup_logging`.

        Returns:
            Числовой уровень логирования.
        """
        if explicit is not None:
            return self.parse_level(explicit)
        if self.level:
            return self.parse_level(self.level)
        if self.is_debug_profile:
            return logging.DEBUG
        return self.parse_level(self.default_level)

    def use_json(self) -> bool:
        """Определить, нужен ли JSON-формат вывода.

        Returns:
            `True` для `format='json'` либо для `auto` вне `debug_profiles`.
        """
        if self.format != 'auto':
            return self.format == 'json'
        return not self.is_debug_profile

    @property
    def noisy_level_value(self) -> int:
        """Числовой уровень для шумных логгеров.

        Returns:
            Числовое значение `noisy_level`.
        """
        return self.parse_level(self.noisy_level)

    @property
    def is_debug_profile(self) -> bool:
        """Признак профиля с отладочным выводом.

        Профиль читается из окружения напрямую: логирование настраивается раньше,
        чем какой-либо конфиг успевает зафиксировать `app_env`.

        Returns:
            `True`, если активный профиль перечислен в `debug_profiles`.
        """
        return detect_profile().value in self.debug_profiles

    def child_name(self, module: str) -> str:
        """Построить полное имя дочернего логгера.

        Args:
            module: Имя модуля или произвольный суффикс.

        Returns:
            Имя вида `<name>.<suffix>`.
        """
        suffix = module.removeprefix('src.').removeprefix(f'{self.name}.')
        if suffix in {self.name, ''}:
            return self.name
        return f'{self.name}.{suffix}'

    def check_invariants(self) -> None:
        """Проверить согласованность конфига логирования.

        Raises:
            ValueError: Если уровень не распознан, имя логгера пусто либо
                в production ослаблены маскирование и формат вывода.
        """
        if not self.name.strip():
            raise ValueError('name не может быть пустым')

        # Валидируем уровни здесь, а не в field_validator: parse_level общий для трёх полей.
        for field in ('default_level', 'noisy_level'):
            self.parse_level(getattr(self, field))
        if self.level:
            self.parse_level(self.level)

        if not self.is_production:
            return

        if not self.mask:
            raise ValueError('mask=False запрещён в production: секреты уедут в stdout')
        if self.format == 'text':
            raise ValueError('в production нужен json-формат: текстовый вывод не разбирается сборщиками логов')
