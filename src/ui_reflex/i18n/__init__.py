"""Локализация интерфейса: каталоги, реактивные подписи, даты и коды ошибок.

Публичная поверхность пакета:
    - `t('nav.today')` — Var-подпись для компонентов (реактивно на смену языка);
    - `resolve(...)` — серверный текст по ключу (без Reflex);
    - `translate_error(code, locale)` — текст по машинному коду ошибки;
    - `format_datetime(...)` — дата по локали с явными названиями месяцев;
    - `plural(...)` — форма существительного по числу (RU три, EN две);
    - `I18nState` — зеркало языка интерфейса для рендера.

Каталоги читаются из `config/i18n/*.toml` один раз при импорте пакета;
генерации `.po` нет.
"""

from src.ui_reflex.i18n.catalog import CATALOGS, DEFAULT_LOCALE, KEYS, LOCALES, catalog_for, resolve
from src.ui_reflex.i18n.dates import format_date, format_datetime, format_short_datetime
from src.ui_reflex.i18n.errors import error_hint, error_key, translate_error
from src.ui_reflex.i18n.plural import plural
from src.ui_reflex.i18n.state import I18nState, t

__all__ = [
    'CATALOGS',
    'DEFAULT_LOCALE',
    'KEYS',
    'LOCALES',
    'I18nState',
    'catalog_for',
    'error_hint',
    'error_key',
    'format_date',
    'format_datetime',
    'format_short_datetime',
    'plural',
    'resolve',
    't',
    'translate_error',
]
