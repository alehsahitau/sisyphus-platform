"""Политика лимита JSON-тела для `/auth/*`: маленькие запросы не раздувают память.

Тело читается заранее до вызова приложения, чтобы широкий `except` в обработчике
не превратил превышение лимита в пустой ввод. Общий ASGI-механизм и отправку
413 даёт `BodyLimitMiddleware` из `runtime/body_limit.py`.
"""

from __future__ import annotations

from src.infrastructure.logging import get_logger
from src.ui_reflex.runtime.body_limit import BodyLimitPolicy

__all__ = ['MAX_AUTH_BODY_BYTES', 'auth_body_limit_policy']

_log = get_logger(__name__)

#: Верхняя граница тела запроса к `/auth/*` (JSON с логином/паролем/токеном).
MAX_AUTH_BODY_BYTES = 32 * 1024

#: Методы мутаций под `/auth/`, для которых действует лимит.
_AUTH_METHODS = frozenset({'POST', 'PUT', 'PATCH'})


def auth_body_limit_policy(*, max_bytes: int = MAX_AUTH_BODY_BYTES) -> BodyLimitPolicy:
    """Собрать политику pre-read для JSON-границы `/auth/*`."""
    return BodyLimitPolicy(
        max_bytes=max_bytes,
        methods=_AUTH_METHODS,
        path_prefixes=('/auth',),
        mode='pre_read',
        warning_event='auth: тело запроса отклонено по размеру',
        invalid_length_event='auth: Content-Length не число',
        log=lambda: _log,
    )
