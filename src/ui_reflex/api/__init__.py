"""HTTP API v1 (`/api/v1`): read-эндпоинты и общий ASGI-барьер.

Пакет монтируется в `auth_app` (`Mount('/api/v1')`), поэтому отдельного
приложения и порта нет. Cookie-аутентификация, CSRF, rate-limit, лимит тела и
DTO-allow-list — здесь; write-эндпоинты добавляет W4 поверх тех же конвенций.
"""

from __future__ import annotations

from typing import Any

from src.ui_reflex.api.router import build_api_app, get_api_app, reset_api_app

__all__ = ['api_app', 'build_api_app', 'get_api_app', 'reset_api_app']


def __getattr__(name: str) -> Any:
    """Ленивый `api_app`: не строит приложение при импорте пакета."""
    if name == 'api_app':
        return get_api_app()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
