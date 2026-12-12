"""Per-user rate-limit `/api/v1` (in-process).

Фиксированное окно на пользователя, как login-throttle. Это не распределённый
лимитер: несколько реплик UI считают запросы раздельно — то же ограничение, что
у login-throttle. Ключ — `principal.user_id`, а не IP: proxy-заголовки без
`REFLEX_TRUSTED_PROXY_HOPS` недостоверны.
"""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Final

from src.infrastructure.logging import get_logger
from src.ui_reflex.api.auth import PRINCIPAL_SCOPE_KEY
from src.ui_reflex.auth.http import error_response

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.types import ASGIApp, Receive, Scope, Send

__all__ = ['ApiRateLimitMiddleware', 'InMemoryApiRateLimiter']

_log = get_logger(__name__)

#: Верхняя граница числа отслеживаемых пользователей по умолчанию.
_DEFAULT_MAX_TRACKED_USERS: Final = 4096


@dataclass(slots=True)
class _Window:
    """Текущее окно пользователя: начало и число запросов."""

    window_start: float
    count: int


class InMemoryApiRateLimiter:
    """Скользящее (фиксированное) окно запросов по principal."""

    def __init__(
        self,
        *,
        requests: int,
        window_seconds: float,
        clock: Callable[[], float] | None = None,
        max_tracked_users: int = _DEFAULT_MAX_TRACKED_USERS,
    ) -> None:
        """Собрать лимитер.

        Args:
            requests: Сколько запросов разрешено в окне.
            window_seconds: Длительность окна.
            clock: Монотонные часы (подменяются в тестах).
            max_tracked_users: Верхняя граница числа отслеживаемых пользователей.

        Raises:
            ValueError: Лимит, окно или размер кэша не положительны.
        """
        if requests <= 0 or window_seconds <= 0 or max_tracked_users <= 0:
            raise ValueError('requests, window_seconds и max_tracked_users должны быть положительными')
        self._requests = requests
        self._window_seconds = window_seconds
        self._clock = clock or monotonic
        self._max_entries = max_tracked_users
        self._entries: dict[str, _Window] = {}

    @property
    def tracked_users(self) -> int:
        """Сколько пользователей сейчас отслеживается (для тестов и метрик)."""
        return len(self._entries)

    def check(self, user_id: str) -> int | None:
        """Учесть запрос; вернуть `retry_after_seconds` при превышении."""
        now = self._clock()
        entry = self._entries.get(user_id)
        if entry is None or now - entry.window_start >= self._window_seconds:
            self._entries[user_id] = _Window(window_start=now, count=1)
            self._prune()
            return None
        if entry.count >= self._requests:
            # Окно фиксированное: ждать до его конца, минимум секунду.
            return max(1, int(entry.window_start + self._window_seconds - now) + 1)
        entry.count += 1
        return None

    def _prune(self) -> None:
        """Не дать словарю расти: вытеснять только истёкшие окна."""
        if len(self._entries) <= self._max_entries:
            return
        overflow = len(self._entries) - self._max_entries
        now = self._clock()
        stale = sorted(
            (key for key, entry in self._entries.items() if now - entry.window_start >= self._window_seconds),
            key=lambda key: self._entries[key].window_start,
        )
        for key in stale[:overflow]:
            self._entries.pop(key, None)
        overflow = len(self._entries) - self._max_entries
        if overflow <= 0:
            return
        # Активные окна не снимаем ради места: иначе переполнение ослабляло бы лимит.
        oldest = sorted(self._entries, key=lambda key: self._entries[key].window_start)
        for key in oldest[:overflow]:
            self._entries.pop(key, None)


class ApiRateLimitMiddleware:
    """Применять лимитер к проверенному principal до обработчика."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        limiter: InMemoryApiRateLimiter,
        enabled: bool = True,
        requests: int = 0,
        window_seconds: float = 0.0,
    ) -> None:
        """Сохранить приложение и лимитер."""
        self._app = app
        self._limiter = limiter
        self._enabled = enabled
        self._requests = requests
        self._window_seconds = window_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Отказать 429 при исчерпании лимита пользователя."""
        if scope['type'] != 'http' or not self._enabled:
            await self._app(scope, receive, send)
            return
        session = scope.get('state', {}).get(PRINCIPAL_SCOPE_KEY)
        user_id = getattr(session, 'user_id', None) if session is not None else None
        if not user_id:
            await self._app(scope, receive, send)
            return
        retry_after = self._limiter.check(str(user_id))
        if retry_after is None:
            await self._app(scope, receive, send)
            return
        _log.warning(
            'api: лимит запросов',
            extra={
                'code': 'too_many_attempts',
                'user_id': str(user_id),
                'limit': self._requests,
                'window_seconds': self._window_seconds,
                'retry_after_seconds': retry_after,
            },
        )
        response = error_response(
            429,
            'too_many_attempts',
            'Слишком много запросов. Повторите позже.',
            retry_after=retry_after,
        )
        await response(scope, receive, send)
