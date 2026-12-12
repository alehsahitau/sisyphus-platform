"""HTTP API v1 (`/api/v1`): read-эндпоинты и общий ASGI-барьер.

Пакет монтируется в `auth_app` (`Mount('/api/v1')`), поэтому отдельного
приложения и порта нет. Cookie-аутентификация, CSRF, rate-limit, лимит тела и
DTO-allow-list — здесь; write-эндпоинты добавляет W4 поверх тех же конвенций.
"""

from src.ui_reflex.api.router import api_app, build_api_app

__all__ = ['api_app', 'build_api_app']
