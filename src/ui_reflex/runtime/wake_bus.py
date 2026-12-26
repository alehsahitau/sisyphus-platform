"""Процессный реестр пробуждения сессий: сигнал LISTEN/NOTIFY → ожидающие задачи.

`WakeBus` живёт в памяти процесса, а не в `rx.State` (там только JSON-примитивы).
Ожидающие follower/watcher ждут `asyncio.Event` по `client_token`; сигнал от
UI-слушателя PostgreSQL будит всех текущих ожидающих и помнит один отложенный
сигнал для токена без ожидающих, чтобы пробуждение не потерялось между тиками.
Реестр ограничен по числу токенов: сигналы без ожидающих вытесняются как LRU и
не растут бесконечно при отключённых вкладках.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field

__all__ = ['DEFAULT_MAX_TOKENS', 'WakeBus', 'get_wake_bus', 'reset_wake_bus']

#: Верхняя граница токенов без ожидающих в реестре.
DEFAULT_MAX_TOKENS = 4096


@dataclass(slots=True)
class _Channel:
    """Ожидающие события и отложенный сигнал одного `client_token`."""

    waiters: set[asyncio.Event] = field(default_factory=set)
    pending: bool = False


class WakeBus:
    """Loop-local реестр: все методы вызываются в одном event loop.

    Не является потокобезопасной структурой: `wait` создаёт `asyncio.Event`
    в текущем цикле, а `signal`/`clear` будятся из задач того же цикла.
    """

    def __init__(self, *, max_tokens: int = DEFAULT_MAX_TOKENS) -> None:
        """Создать реестр с верхней границей токенов без ожидающих."""
        if max_tokens < 1:
            raise ValueError('max_tokens должен быть положительным.')
        self._max_tokens = int(max_tokens)
        self._channels: OrderedDict[str, _Channel] = OrderedDict()

    def __len__(self) -> int:
        """Число известных токенов (для диагностики и тестов)."""
        return len(self._channels)

    def has_pending(self, token: str) -> bool:
        """Есть ли у токена отложенный непотреблённый сигнал."""
        channel = self._channels.get(token)
        return channel is not None and channel.pending

    def signal(self, token: str) -> None:
        """Разбудить всех ожидающих токена либо запомнить один отложенный сигнал."""
        if not token:
            return
        channel = self._channels.get(token)
        if channel is None:
            channel = _Channel()
            self._channels[token] = channel
            self._evict_overflow()
        else:
            self._channels.move_to_end(token)
        if channel.waiters:
            for event in tuple(channel.waiters):
                event.set()
            return
        channel.pending = True

    async def wait(self, token: str, timeout: float | None = None) -> bool:  # noqa: ASYNC109 - сигнатура публичного API
        """Дождаться сигнала токена или таймаута.

        Returns:
            `True` при сигнале (включая отложенный до вызова и пришедший в
            момент таймаута), `False` — по таймауту. Пустой токен не
            регистрируется: вызов ждёт таймаут и возвращает `False`.
        """
        if not token:
            if timeout is not None and timeout > 0:
                await asyncio.sleep(timeout)
            return False

        channel = self._channels.get(token)
        if channel is not None and channel.pending:
            channel.pending = False
            self._drop_if_idle(token, channel)
            return True

        if timeout is not None and timeout <= 0:
            return False

        if channel is None:
            channel = _Channel()
            self._channels[token] = channel
            self._evict_overflow()
        else:
            self._channels.move_to_end(token)

        event = asyncio.Event()
        channel.waiters.add(event)
        try:
            if timeout is None:
                await event.wait()
                return True
            try:
                await asyncio.wait_for(event.wait(), timeout)
            except TimeoutError:
                # Сигнал мог прийти одновременно с таймаутом: не теряем его.
                return event.is_set()
            return True
        finally:
            channel.waiters.discard(event)
            self._drop_if_idle(token, channel)

    def clear(self, token: str) -> None:
        """Убрать токен и разбудить его ожидающих (отключение/остановка).

        Пробуждение при очистке — не событие данных: caller всё равно обязан
        перепроверить живую сессию и владельца.
        """
        channel = self._channels.pop(token, None)
        if channel is None:
            return
        channel.pending = False
        for event in tuple(channel.waiters):
            event.set()

    def clear_all(self) -> None:
        """Очистить все токены (остановка процесса и изоляция тестов)."""
        for token in tuple(self._channels):
            self.clear(token)

    def _drop_if_idle(self, token: str, channel: _Channel) -> None:
        if channel.waiters or channel.pending:
            return
        if self._channels.get(token) is channel:
            del self._channels[token]

    def _evict_overflow(self) -> None:
        while len(self._channels) > self._max_tokens:
            victim = next(
                (name for name, channel in self._channels.items() if not channel.waiters),
                None,
            )
            if victim is None:
                # Все токены имеют ожидающих: не рвём живые ожидания, временно
                # превышаем лимит; переполнение рассосётся на их таймаутах.
                return
            if victim == next(reversed(self._channels)):
                # Не вытесняем только что добавленный токен: иначе его
                # отложенный сигнал потерялся бы сразу после записи.
                return
            self._channels.pop(victim)


_DEFAULT_BUS: WakeBus | None = None


def get_wake_bus() -> WakeBus:
    """Вернуть процессный реестр пробуждения, создав его при первом обращении."""
    global _DEFAULT_BUS  # noqa: PLW0603 - процессный синглтон без состояния сессии
    if _DEFAULT_BUS is None:
        _DEFAULT_BUS = WakeBus()
    return _DEFAULT_BUS


def reset_wake_bus() -> WakeBus:
    """Заменить процессный реестр новым (изоляция тестов и перезапуск)."""
    global _DEFAULT_BUS  # noqa: PLW0603 - процессный синглтон без состояния сессии
    _DEFAULT_BUS = WakeBus()
    return _DEFAULT_BUS
