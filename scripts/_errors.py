"""Санитизация сообщений CLI, чтобы DSN и пароль не попадали в stderr."""

from __future__ import annotations

from urllib.parse import urlsplit


def sanitize_error(exc: BaseException, dsn: str = '') -> str:
    """Вернуть текст ошибки без DSN и его пароля."""
    message = str(exc)
    if not dsn:
        return message
    message = message.replace(dsn, '<dsn>')
    password = urlsplit(dsn).password
    if password:
        message = message.replace(password, '<secret>')
    return message
