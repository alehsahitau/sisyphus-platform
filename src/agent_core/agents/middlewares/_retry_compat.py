"""Минимальные retry-предикаты поверх pinned-контракта LangChain.

Сами циклы повторов, backoff и обработка `GraphBubbleUp`/`on_failure` живут в
базовых `ModelRetryMiddleware`/`ToolRetryMiddleware` (LangChain 1.7). Здесь
остаются только предикаты, которые нужны фабрикам по умолчанию: `LangChain`
не экспортирует их публично, а импорт приватного `langchain.agents.middleware._retry`
запрещён контрактом репозитория.
"""

from __future__ import annotations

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
    'default_retry_on',
    'retry_tool_on',
    'should_retry_exception',
]
