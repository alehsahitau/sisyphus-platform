"""Тексты серверных ошибок по машинному коду и причине.

Сервер отдаёт стабильный код, а клиент подставляет локализованную подпись по
коду. Неизвестный код показывает общее сообщение: серверный текст не выводится
пользователю и остаётся только для логов и совместимости вызовов.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.i18n import DEFAULT_LOCALE, known_keys, resolve

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ['error_hint', 'error_key', 'translate_error']


def error_key(code: str) -> str:
    """Ключ каталога для машинного кода ошибки (`forbidden` → `errors.forbidden`)."""
    return f'errors.{code}'


def translate_error(code: str, locale: str = DEFAULT_LOCALE, *, message: str = '') -> str:
    """Локализованный текст по коду; неизвестный или пустой код — `errors.internal`.

    Args:
        code: Машинный код из `ApplicationError.code` или реестра события.
        locale: Язык интерфейса аккаунта.
        message: Серверное сообщение для логов/совместимости; пользователю не
            показывается, чтобы EN-интерфейс не получил произвольный RU-текст.
    """
    del message
    key = error_key(str(code or ''))
    if key in known_keys():
        return resolve(key, locale)
    return resolve('errors.internal', locale)


def error_hint(
    code: str,
    locale: str = DEFAULT_LOCALE,
    *,
    reason: str = '',
    params: Mapping[str, object] | None = None,
) -> str:
    """Подсказка «что сделать» по коду и причине ошибки; `''`, если её нет.

    Причина (`error_reasons.<code>_<reason>`) конкретнее общего совета по коду
    (`error_hints.<code>`), поэтому проверяется первой. Неизвестная причина
    откатывается к подсказке по коду, а не к пустому месту.

    Args:
        code: Машинный код ошибки.
        locale: Язык интерфейса аккаунта.
        reason: Машинная причина из `details.reason` (может быть пустой).
        params: Значения плейсхолдеров шаблона подсказки.

    Returns:
        Локализованная подсказка или пустая строка.
    """
    keys = known_keys()
    values = dict(params or {})
    code_key = str(code or '')
    reason_value = str(reason or '')
    if code_key and reason_value:
        reason_key = f'error_reasons.{code_key}_{reason_value}'
        if reason_key in keys:
            return resolve(reason_key, locale, **values)
    hint_key = f'error_hints.{code_key}'
    if code_key and hint_key in keys:
        return resolve(hint_key, locale, **values)
    return ''
