"""Локальная совместимость retry-утилит LangChain.

LangChain 1.7 не экспортирует `calculate_delay`/`default_retry_on`/
`should_retry_exception` публично; они живут в
`langchain.agents.middleware._retry`. Чтобы не зависеть от приватного модуля,
здесь зафиксирована совместимая реализация. При появлении публичного API
модуль удаляется вместе с импортами.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Literal

from langchain_core.exceptions import ModelError

#: Тип условия повтора: кортеж типов исключений или предикат.
type RetryOn = tuple[type[Exception], ...] | Callable[[Exception], bool]

#: Поведение после исчерпания попыток.
type OnFailure = Literal['continue', 'error'] | Callable[[Exception], str]


def default_retry_on(exc: BaseException) -> bool:
    """Вернуть `True`, если исключение считается транзиентным по умолчанию."""
    if not isinstance(exc, Exception):
        return False
    if isinstance(exc, ModelError):
        return exc.is_retryable
    return True


def should_retry_exception(exc: Exception, retry_on: RetryOn) -> bool:
    """Проверить исключение по кортежу типов или предикату `retry_on`."""
    if callable(retry_on):
        return bool(retry_on(exc))
    return isinstance(exc, retry_on)


def calculate_delay(
    retry_number: int,
    *,
    backoff_factor: float,
    initial_delay: float,
    max_delay: float,
    jitter: bool,
) -> float:
    """Вычислить задержку перед повтором с экспоненциальным backoff и джиттером."""
    delay = initial_delay if backoff_factor == 0.0 else initial_delay * (backoff_factor**retry_number)
    delay = min(delay, max_delay)

    if jitter and delay > 0:
        jitter_amount = delay * 0.25
        delay += random.uniform(-jitter_amount, jitter_amount)  # noqa: S311 - джиттер, не криптография
        delay = max(0, delay)

    return float(delay)


#: Терминальные ошибки инструмента: повтор не поможет, модель должна исправить ввод.
_TERMINAL_TOOL_EXCEPTIONS: tuple[type[Exception], ...] = (
    ValueError,
    TypeError,
    KeyError,
    PermissionError,
    FileNotFoundError,
    NotImplementedError,
)


def retry_tool_on(exc: Exception) -> bool:
    """Классифицировать ошибку инструмента: повторять только транзиентные.

    Терминальные ошибки (невалидные аргументы, отсутствие прав/файла,
    нереализованная операция) не ретраятся: повтор даст тот же результат.
    """
    if isinstance(exc, _TERMINAL_TOOL_EXCEPTIONS):
        return False
    return default_retry_on(exc)


__all__ = [
    'OnFailure',
    'RetryOn',
    'calculate_delay',
    'default_retry_on',
    'retry_tool_on',
    'should_retry_exception',
]
