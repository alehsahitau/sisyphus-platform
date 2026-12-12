"""Краткоживущее хранилище ключей MCP-сессий (только память процесса).

Ключ пользовательского MCP-сервера приходит из формы, живёт в памяти сессии и
передаётся worker'у на время запуска. Запись привязана к запуску
(`user_id, run_id, server_id`): два запуска одного пользователя не должны
обмениваться credential. TTL, owner-scoped, без логирования и сериализации в
чекпоинты; при записи и чтении истёкшие записи удаляются, размер ограничен.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

__all__ = ['InMemoryMCPCredentialStore']

#: Верхняя граница числа записей: длинноживущий worker не должен расти без предела.
_MAX_ENTRIES = 512


@dataclass(slots=True)
class _Token:
    """Токен с моментом истечения (monotonic)."""

    value: str
    expires_at: float


@dataclass(slots=True)
class InMemoryMCPCredentialStore:
    """TTL-хранилище токенов по `(user_id, run_id, server_id)`."""

    ttl_sec: float = 7200.0
    max_entries: int = _MAX_ENTRIES
    _tokens: dict[tuple[str, str, str], _Token] = field(default_factory=dict)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _monotonic: Callable[[], float] = field(default=time.monotonic)

    async def set(self, *, user_id: str, server_id: str, token: str, run_id: str = '') -> None:
        """Сохранить токен (пустой токен удаляет запись).

        `run_id` по умолчанию пуст для прямых вызовов вне запуска; инструменты
        читают только точное совпадение с контекстом запуска.
        """
        key = (user_id, run_id, server_id)
        async with self._lock:
            if not token:
                self._tokens.pop(key, None)
                return
            self._put_locked(key, token)

    async def load_run(self, *, user_id: str, run_id: str, secrets: Mapping[str, str]) -> None:
        """Загрузить ключи запуска (server_id -> token), не логируя значения."""
        async with self._lock:
            for server_id, token in secrets.items():
                if token:
                    self._put_locked((user_id, run_id, str(server_id)), str(token))

    async def get(self, *, user_id: str, server_id: str, run_id: str) -> str | None:
        """Вернуть действующий токен только для указанного запуска."""
        key = (user_id, run_id, server_id)
        async with self._lock:
            self._prune_locked()
            item = self._tokens.get(key)
            if item is None or item.expires_at <= self._monotonic():
                self._tokens.pop(key, None)
                return None
            return item.value

    async def clear_run(self, *, user_id: str, run_id: str) -> None:
        """Удалить все токены запуска после терминального статуса."""
        async with self._lock:
            for key in [key for key in self._tokens if key[0] == user_id and key[1] == run_id]:
                self._tokens.pop(key, None)

    async def clear_user(self, user_id: str) -> None:
        """Удалить все токены пользователя (logout, конец запуска)."""
        async with self._lock:
            for key in [key for key in self._tokens if key[0] == user_id]:
                self._tokens.pop(key, None)

    async def clear_server(self, *, user_id: str, server_id: str) -> None:
        """Удалить токены сервера во всех запусках (удаление/ошибка)."""
        async with self._lock:
            for key in [key for key in self._tokens if key[0] == user_id and key[2] == server_id]:
                self._tokens.pop(key, None)

    def _put_locked(self, key: tuple[str, str, str], token: str) -> None:
        """Записать токен, предварительно убрав истёкшие и лишние записи."""
        now = self._monotonic()
        self._prune_locked(now)
        self._tokens[key] = _Token(value=token, expires_at=now + self.ttl_sec)
        while len(self._tokens) > max(1, self.max_entries):
            oldest = min(self._tokens, key=lambda item: self._tokens[item].expires_at)
            self._tokens.pop(oldest, None)

    def _prune_locked(self, now: float | None = None) -> None:
        """Удалить все истёкшие записи, а не только запрошенный ключ."""
        moment = self._monotonic() if now is None else now
        for key in [key for key, item in self._tokens.items() if item.expires_at <= moment]:
            self._tokens.pop(key, None)
