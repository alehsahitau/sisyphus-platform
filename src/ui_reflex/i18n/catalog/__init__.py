"""Каталоги подписей интерфейса: TOML-данные и закрытый набор локалей.

Тексты лежат в `config/i18n/{ru,en}.toml` и читаются один раз при импорте
пакета. `I18nConfig` проверяет паритет ключей, одинаковые плейсхолдеры и
покрытие кодов `ApplicationError`, поэтому здесь остаются только константы и
доступ. Ключи плоские (`nav.today`), а в TOML они записаны секциями и
разворачиваются в плоский вид при загрузке.

Значение по умолчанию — RU: анонимный посетитель и аккаунт без явного выбора
видят русский интерфейс.
"""

from __future__ import annotations

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.infrastructure.config.i18n import I18nConfig

__all__ = [
    'CATALOGS',
    'DEFAULT_LOCALE',
    'KEYS',
    'LOCALES',
    'catalog_for',
    'resolve',
]

#: Порядок показа в переключателе языка; набор сверяется с `SUPPORTED_LOCALES`
#: тестом, потому что порядок — презентационное решение, а набор — контракт.
LOCALES: tuple[str, ...] = ('ru', 'en')

_CONFIG = I18nConfig.load()

#: Каталоги по локали в порядке показа. Мутировать нельзя: это общая таблица
#: процесса; `catalog_for` отдаёт копию для состояния сессии.
CATALOGS: dict[str, dict[str, str]] = {locale: dict(_CONFIG.catalogs[locale]) for locale in LOCALES}

#: Полный набор ключей (одинаков в обеих локалях).
KEYS: frozenset[str] = frozenset(CATALOGS[DEFAULT_LOCALE])


def catalog_for(locale: str) -> dict[str, str]:
    """Вернуть копию каталога локали; неизвестная локаль сводится к RU.

    Копия, а не ссылка: состояние сессии не должно мутировать общую таблицу.
    """
    return dict(CATALOGS.get(locale, CATALOGS[DEFAULT_LOCALE]))


def resolve(key: str, locale: str = DEFAULT_LOCALE, **values: object) -> str:
    """Вернуть подпись по ключу для серверного текста (без Reflex).

    Args:
        key: Плоский ключ каталога.
        locale: Язык интерфейса аккаунта.
        values: Плейсхолдеры шаблона (`{count}`, `{expires}`); без них строка
            отдаётся как есть.

    Raises:
        KeyError: Ключа нет в каталоге: это ошибка программиста, а не ввод
            пользователя, поэтому отказ явный.
    """
    if key not in KEYS:
        raise KeyError(f'Неизвестный ключ каталога: {key!r}')
    template = CATALOGS.get(locale, CATALOGS[DEFAULT_LOCALE])[key]
    return template.format(**values) if values else template
