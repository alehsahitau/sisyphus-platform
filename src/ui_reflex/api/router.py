"""Сборка ASGI-приложения `/api/v1` и таблица read-маршрутов.

Порядок middleware обязателен: `Starlette.add_middleware()` вставляет в начало
`user_middleware`, поэтому последний добавленный — самый внешний. Итог:
response → cookie → rate-limit → body → routes. Cookie-аутентификация снаружи
лимитера, иначе лимитер не видит principal.
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING, Any

from starlette.applications import Starlette
from starlette.routing import Route

from src.infrastructure.config.api import ApiSettings
from src.ui_reflex.api.auth import ApiCookieAuthMiddleware
from src.ui_reflex.api.middleware import ApiResponseMiddleware, api_body_limit_policy
from src.ui_reflex.api.rate_limit import ApiRateLimitMiddleware, InMemoryApiRateLimiter
from src.ui_reflex.api.reads import (
    get_capabilities,
    get_citation_detail,
    get_conversation_messages,
    get_conversation_snapshot,
    get_conversation_state,
    get_conversation_view,
    get_me,
    get_run,
    get_run_events,
    list_conversations,
    list_runs,
)
from src.ui_reflex.api.stream import STREAM_RUNTIME_STATE_KEY, default_stream_runtime, stream_run_events
from src.ui_reflex.api.tokens_routes import token_routes
from src.ui_reflex.api.writes import write_routes
from src.ui_reflex.runtime.body_limit import BodyLimitMiddleware

__all__ = ['READ_ROUTES', 'WRITE_ROUTES', 'api_app', 'build_api_app', 'get_api_app', 'reset_api_app']

if TYPE_CHECKING:
    # Ленивый атрибут через module-level `__getattr__`; объявление нужно статике.
    api_app: Starlette


READ_ROUTES: tuple[Route, ...] = (
    Route('/capabilities', get_capabilities, methods=['GET']),
    Route('/me', get_me, methods=['GET']),
    Route('/citations/detail', get_citation_detail, methods=['GET']),
    Route('/conversations', list_conversations, methods=['GET']),
    Route('/conversations/{conversation_id}/state', get_conversation_state, methods=['GET']),
    Route('/conversations/{conversation_id}/snapshot', get_conversation_snapshot, methods=['GET']),
    Route('/conversations/{conversation_id}/messages', get_conversation_messages, methods=['GET']),
    Route('/conversations/{conversation_id}/view', get_conversation_view, methods=['GET']),
    Route('/runs', list_runs, methods=['GET']),
    Route('/runs/{run_id}', get_run, methods=['GET']),
    Route('/runs/{run_id}/events', get_run_events, methods=['GET']),
    Route('/runs/{run_id}/stream', stream_run_events, methods=['GET']),
)

#: Точка расширения write-слоя: здесь маршруты, которые пишут состояние.
#: CLI-токены и диалоговые маршруты (`writes`) живут в одном приложении.
WRITE_ROUTES: tuple[Route, ...] = (*token_routes, *write_routes)


def build_api_app(settings: ApiSettings | None = None) -> Starlette:
    """Собрать API-приложение с middleware в фиксированном порядке."""
    resolved = settings if settings is not None else ApiSettings.load()
    rate = resolved.rate_limit
    limiter = InMemoryApiRateLimiter(
        requests=rate.requests,
        window_seconds=rate.window_seconds,
        max_tracked_users=rate.max_tracked_users,
    )
    app = Starlette(routes=[*READ_ROUTES, *WRITE_ROUTES])
    setattr(app.state, STREAM_RUNTIME_STATE_KEY, default_stream_runtime())
    app.add_middleware(BodyLimitMiddleware, policies=(api_body_limit_policy(),))
    app.add_middleware(
        ApiRateLimitMiddleware,
        limiter=limiter,
        enabled=rate.enabled,
        requests=rate.requests,
        window_seconds=rate.window_seconds,
    )
    app.add_middleware(ApiCookieAuthMiddleware)
    app.add_middleware(ApiResponseMiddleware)
    return app


@lru_cache(maxsize=1)
def _singleton_api_app() -> Starlette:
    """Собрать процессный singleton API-приложения отложенно."""
    return build_api_app()


def get_api_app() -> Starlette:
    """Вернуть API-приложение, создав его при первом обращении."""
    return _singleton_api_app()


def reset_api_app() -> None:
    """Сбросить singleton API-приложения (тесты и смена настроек)."""
    _singleton_api_app.cache_clear()


def __getattr__(name: str) -> Any:
    """Ленивый `api_app`: импорт модуля не читает `ApiSettings` и не строит приложение."""
    if name == 'api_app':
        return get_api_app()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
