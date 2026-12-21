"""Общий кэш подтверждения credential с окном перепроверки и stale-fallback.

Одинаковая политика для cookie-сессии и CLI-токена: ключ — SHA-256 credential,
успешное подтверждение переиспользуется в окне перепроверки, кратковременный
сбой хранилища терпится не дольше stale-limit, отрицательный ответ кэш
инвалидирует. Сырое значение credential в памяти словаря не хранится.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable

_Window = float | Callable[[], float]
_Size = int | Callable[[], int]


@dataclass(frozen=True, slots=True)
class ConfirmationOutcome[T]:
    """Итог подтверждения: значение из кэша/резолвера, признак свежести и сбой.

    Attributes:
        value: Подтверждённое значение либо последнее успешное из кэша.
        fresh: Значение получено реальным обращением к резолверу.
        stale: Значение взято из просроченного кэша после сбоя резолвера.
        error: Исключение резолвера, если обращение завершилось сбоем.
    """

    value: T | None = None
    fresh: bool = False
    stale: bool = False
    error: Exception | None = None


def _window(value: _Window) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    return float(value())


def _size(value: _Size) -> int:
    if isinstance(value, int):
        return int(value)
    return int(value())


class ConfirmationCache[T]:
    """Кэш подтверждённых credential'ов с callback-резолвером."""

    def __init__(
        self,
        *,
        recheck_seconds: _Window,
        stale_limit_seconds: _Window,
        max_entries: _Size = 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Настроить окна и границу памяти.

        Args:
            recheck_seconds: Окно доверия без обращения к хранилищу.
            stale_limit_seconds: Сколько терпим недоступное хранилище после успеха.
            max_entries: Верхняя граница числа записей (защита от роста памяти).
            clock: Источник монотонного времени (подменяется в тестах).
        """
        self._recheck_seconds = recheck_seconds
        self._stale_limit_seconds = stale_limit_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._entries: dict[str, tuple[float, T]] = {}

    @property
    def entries(self) -> dict[str, tuple[float, T]]:
        """Внутренняя карта для диагностики/тестов; ключ — SHA-256 токена."""
        return self._entries

    @staticmethod
    def token_key(token: str) -> str:
        """Хеш opaque-токена для ключа кэша."""
        return hashlib.sha256(token.encode('utf-8')).hexdigest()

    def clear(self) -> None:
        """Очистить кэш (тесты, смена конфигурации)."""
        self._entries.clear()

    def forget(self, token: str) -> None:
        """Удалить запись конкретного credential'а."""
        if token:
            self._entries.pop(self.token_key(token), None)

    def forget_where(self, predicate: Callable[[T], bool]) -> int:
        """Удалить записи по значению; вернуть число удалённых."""
        keys = [key for key, (_, value) in self._entries.items() if predicate(value)]
        for key in keys:
            self._entries.pop(key, None)
        return len(keys)

    async def confirm(self, token: str, resolver: Callable[[str], Awaitable[T | None]]) -> ConfirmationOutcome[T]:
        """Подтвердить credential через `resolver` с переиспользованием окна.

        Args:
            token: Сырой credential из cookie или заголовка.
            resolver: Обращение к хранилищу; `None` — явный отказ.

        Returns:
            Исход с подтверждённым значением, stale-значением либо ошибкой.
        """
        key = self.token_key(token)
        now = self._clock()
        cached = self._entries.get(key)
        if cached is not None and 0.0 <= now - cached[0] < _window(self._recheck_seconds):
            return ConfirmationOutcome(value=cached[1])
        try:
            value = await resolver(token)
        except Exception as exc:  # noqa: BLE001 - сбой хранилища не равен отзыву credential'а
            if cached is not None and now - cached[0] < _window(self._stale_limit_seconds):
                return ConfirmationOutcome(value=cached[1], stale=True, error=exc)
            if self._entries.get(key) is cached:
                # Не удалять запись, которую параллельная проверка уже обновила.
                self._entries.pop(key, None)
            return ConfirmationOutcome(error=exc)
        if value is None:
            if self._entries.get(key) is cached:
                self._entries.pop(key, None)
            return ConfirmationOutcome()
        self._entries[key] = (now, value)
        self._prune(now)
        return ConfirmationOutcome(value=value, fresh=True)

    def _prune(self, now: float) -> None:
        """Не дать кэшу расти неограниченно при массовых credential'ах."""
        limit = _size(self._max_entries)
        if len(self._entries) <= limit:
            return
        stale_limit = _window(self._stale_limit_seconds)
        stale = [key for key, (checked, _) in self._entries.items() if now - checked > stale_limit]
        for key in stale:
            self._entries.pop(key, None)
        if len(self._entries) > limit:
            self._entries.clear()


__all__ = ['ConfirmationCache', 'ConfirmationOutcome']
