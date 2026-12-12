"""Числовые формы подписей: RU три формы, EN две.

Русский выбирает форму по последним цифрам (`1 попытка`, `2 попытки`,
`5 попыток`), английский различает только единственное и множественное.
Каталог хранит все три формы в обеих локалях, чтобы паритет ключей оставался
тестом: у EN формы `few` и `many` совпадают.

Функции работают со строкой каталога и не зависят от Reflex: плюрализация
нужна и проекции, которая собирает текст на сервере.
"""

from __future__ import annotations

from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve

__all__ = ['plural', 'plural_form', 'plural_key']

#: Русские исключения: 11–14 не относятся к форме «одна», хотя оканчиваются на 1–4.
_RU_ONE_TAIL = 1
_RU_FEW_TAIL_MIN = 2
_RU_FEW_TAIL_MAX = 4
_RU_ELEVEN = 11
_RU_TEEN_MIN = 12
_RU_TEEN_MAX = 14


def plural_form(count: int, locale: str = DEFAULT_LOCALE) -> str:
    """Суффикс формы (`one`/`few`/`many`) по числу и локали.

    Отрицательные числа сводятся к модулю: знак не меняет форму существительного.
    Неизвестная локаль считается русской, как и весь каталог.
    """
    absolute = abs(count)
    if locale == 'en':
        return 'one' if absolute == 1 else 'many'
    if absolute % 10 == _RU_ONE_TAIL and absolute % 100 != _RU_ELEVEN:
        return 'one'
    if _RU_FEW_TAIL_MIN <= absolute % 10 <= _RU_FEW_TAIL_MAX and not (_RU_TEEN_MIN <= absolute % 100 <= _RU_TEEN_MAX):
        return 'few'
    return 'many'


def plural_key(count: int, base: str, locale: str = DEFAULT_LOCALE) -> str:
    """Ключ каталога для формы: `chat.activity.attempts` → `...attempts.few`."""
    return f'{base}.{plural_form(count, locale)}'


def plural(count: int, base: str, locale: str = DEFAULT_LOCALE, **values: object) -> str:
    """Подставить число и форму существительного по локали.

    Args:
        count: Число, от которого зависит форма.
        base: Базовый ключ каталога без суффикса формы.
        locale: Язык интерфейса аккаунта.
        values: Дополнительные плейсхолдеры шаблона.

    Raises:
        KeyError: Формы нет в каталоге: это ошибка программиста, а не ввод.
    """
    return resolve(plural_key(count, base, locale), locale).format(count=count, **values)
