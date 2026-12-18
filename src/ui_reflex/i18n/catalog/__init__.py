"""Каталоги подписей интерфейса: серверный адаптер общего реестра.

Тексты лежат в `config/i18n/{ru,en}.toml`, а `I18nConfig` проверяет паритет
ключей, одинаковые плейсхолдеры и покрытие кодов `ApplicationError`. Реестр
каталога живёт в `src.application.i18n`: он не должен зависеть от UI, потому
что оговорку к ответу формирует и worker-процесс. Здесь валидированный набор
устанавливается в реестр один раз при импорте UI.

`KEYS` импортируется после установки: константа пересобирается на месте, а
ранний импорт захватил бы пустой набор.

Значение по умолчанию — RU: анонимный посетитель и аккаунт без явного выбора
видят русский интерфейс.
"""

from __future__ import annotations

from src.application.i18n import (
    CATALOGS,
    DEFAULT_LOCALE,
    LOCALES,
    catalog_for,
    install_catalogs,
    resolve,
)
from src.infrastructure.config.i18n import I18nConfig

__all__ = [
    'CATALOGS',
    'DEFAULT_LOCALE',
    'KEYS',
    'LOCALES',
    'catalog_for',
    'resolve',
]

install_catalogs(I18nConfig.load().catalogs)

from src.application.i18n import KEYS  # noqa: E402 - собирается install_catalogs выше
