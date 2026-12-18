"""Лимит попыток входа по логину (in-process).

Почему это нужно: пароль подбирается через тот же event-канал, что и обычные
действия (`login` — публичный handler). `state_auto_setters` и проверки владельца
частоту не ограничивают, а scrypt на каждый запрос превращает перебор в
«бесплатный» CPU-нагрузчик для атакующего.

Границы:
    * счётчик живёт в процессе UI. Это не распределённый rate limiter: при
      нескольких репликах каждый процесс считает попытки сам;
    * ключ — нормализованный логин. IP здесь недостоверен, пока
      `REFLEX_TRUSTED_PROXY_HOPS` не задан (по умолчанию proxy-заголовки
      игнорируются);
    * пароль и его хеш в структуру не попадают.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from time import monotonic
from typing import TYPE_CHECKING, Final

from src.application.errors import TooManyAttemptsError
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ['InMemoryLoginThrottle']

_log = get_logger(__name__)

#: Сколько неудач в окне приводят к блокировке.
DEFAULT_LIMIT: Final = 5

#: Окно, в котором считаются неудачные попытки.
DEFAULT_WINDOW: Final = timedelta(minutes=15)

#: Длительность блокировки после исчерпания лимита.
DEFAULT_LOCKOUT: Final = timedelta(minutes=15)

#: Верхняя граница числа отслеживаемых логинов (защита от роста памяти).
_MAX_ENTRIES: Final = 4096

#: Сообщения по namespace ключа: одна и та же блокировка не должна называться
#: «входом», когда исчерпан лимит регистрации или восстановления.
_THROTTLE_MESSAGES: Final[dict[str, str]] = {
    'login': 'Слишком много попыток входа. Повторите позже.',
    'register': 'Слишком много попыток регистрации. Повторите позже.',
    'reset': 'Слишком много запросов восстановления. Повторите позже.',
    'token': 'Слишком много неверных токенов. Повторите позже.',
}
_DEFAULT_THROTTLE_MESSAGE: Final = 'Слишком много попыток. Повторите позже.'


def _throttle_message(key: str) -> str:
    """Выбрать сообщение по namespace ключа (`login:`, `register:`, `reset:`)."""
    namespace = key.split(':', 1)[0]
    return _THROTTLE_MESSAGES.get(namespace, _DEFAULT_THROTTLE_MESSAGE)


def _throttle_namespace(key: str) -> str:
    """Вернуть namespace для лога, не раскрывая сам ключ.

    Ключ без известного префикса даёт `unknown`: логин, email или хеш токена в
    `extra` попадать не должны, а по паре `namespace` оператор и так понимает,
    какой лимит сработал.
    """
    prefix, separator, _ = key.partition(':')
    return prefix if separator and prefix in _THROTTLE_MESSAGES else 'unknown'


@dataclass(slots=True)
class _Attempts:
    """Состояние логина: неудачи в окне и время разблокировки."""

    failures: int = 0
    window_start: float = 0.0
    locked_until: float = 0.0


class InMemoryLoginThrottle:
    """Скользящее окно неудачных попыток входа с временной блокировкой."""

    def __init__(
        self,
        *,
        limit: int = DEFAULT_LIMIT,
        window: timedelta = DEFAULT_WINDOW,
        lockout: timedelta = DEFAULT_LOCKOUT,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """Собрать ограничитель.

        Args:
            limit: Число неудач в окне до блокировки.
            window: Окно подсчёта неудач.
            lockout: Длительность блокировки.
            clock: Монотонные часы в секундах (подменяются в тестах).

        Raises:
            ValueError: Параметры не положительные.
        """
        if limit <= 0 or window <= timedelta(0) or lockout <= timedelta(0):
            raise ValueError('limit, window и lockout должны быть положительными')
        self._limit = limit
        self._window_seconds = window.total_seconds()
        self._lockout_seconds = lockout.total_seconds()
        self._clock = clock or monotonic
        self._entries: dict[str, _Attempts] = {}

    async def check(self, username: str) -> None:
        """Отказать, если логин заблокирован.

        Raises:
            TooManyAttemptsError: Блокировка ещё действует.
        """
        entry = self._entries.get(username)
        if entry is None:
            return
        now = self._clock()
        if entry.locked_until <= now:
            return
        retry_after = max(1, int(entry.locked_until - now) + 1)
        _log.warning(
            'вход отклонён: действует блокировка попыток',
            extra={
                'retry_after_seconds': retry_after,
                'namespace': _throttle_namespace(username),
                'key_len': len(username),
            },
        )
        raise TooManyAttemptsError(
            _throttle_message(username),
            details={'retry_after_seconds': retry_after},
        )

    async def register_failure(self, username: str) -> None:
        """Учесть неудачную попытку и заблокировать логин при исчерпании лимита."""
        now = self._clock()
        entry = self._entries.get(username)
        if entry is None or now - entry.window_start >= self._window_seconds:
            entry = _Attempts(window_start=now)
            self._entries[username] = entry
        entry.failures += 1
        if entry.failures >= self._limit:
            entry.failures = 0
            entry.window_start = now
            entry.locked_until = now + self._lockout_seconds
            _log.warning(
                'логин заблокирован после серии неудачных попыток',
                extra={
                    'limit': self._limit,
                    'lockout_seconds': int(self._lockout_seconds),
                    'namespace': _throttle_namespace(username),
                },
            )
        self._prune(now)

    async def register_success(self, username: str) -> None:
        """Сбросить состояние логина после успешного входа."""
        self._entries.pop(username, None)

    def _prune(self, now: float) -> None:
        """Не дать словарю расти неограниченно при разовых попытках."""
        if len(self._entries) <= _MAX_ENTRIES:
            return
        stale = [
            key
            for key, entry in self._entries.items()
            if entry.locked_until <= now and now - entry.window_start >= self._window_seconds
        ]
        for key in stale:
            self._entries.pop(key, None)
        overflow = len(self._entries) - _MAX_ENTRIES
        if overflow <= 0:
            return
        # Действующие блокировки не снимаем: вытесняем только самые старые
        # незаблокированные записи. Иначе переполнение словаря тихо ослабляло
        # бы защиту от перебора.
        candidates = sorted(
            (key for key, entry in self._entries.items() if entry.locked_until <= now),
            key=lambda key: self._entries[key].window_start,
        )
        for key in candidates[:overflow]:
            self._entries.pop(key, None)
        if len(self._entries) > _MAX_ENTRIES:
            _log.warning('кэш попыток входа переполнен при активных блокировках', extra={'entries': len(self._entries)})
