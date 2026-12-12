"""Тексты серверных ошибок по машинному коду.

Сервер отдаёт стабильный `ApplicationError.code` и короткое RU-сообщение, а
интерфейс подставляет локализованную подпись по коду. Полный перевод 300+
сообщений нереалистичен, поэтому переводится закрытый набор кодов, а
неизвестный код честно показывает серверный текст как есть — это фолбэк, а не
приглашение переводить произвольную строку.
"""

from __future__ import annotations

from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, KEYS, resolve

__all__ = ['error_key', 'translate_error']


def error_key(code: str) -> str:
    """Ключ каталога для машинного кода ошибки (`forbidden` → `errors.forbidden`)."""
    return f'errors.{code}'


def translate_error(code: str, locale: str = DEFAULT_LOCALE, *, message: str = '') -> str:
    """Локализованный текст по коду; неизвестный код — серверное сообщение или `internal`.

    Args:
        code: Машинный код из `ApplicationError.code`.
        locale: Язык интерфейса аккаунта.
        message: Серверное RU-сообщение как фолбэк для непереведённого кода.
    """
    key = error_key(code)
    if key in KEYS:
        return resolve(key, locale)
    fallback = message.strip()
    return fallback or resolve('errors.internal', locale)
