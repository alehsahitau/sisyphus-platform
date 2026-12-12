"""Контекст текущего запуска для run-scoped MCP-credentials.

Инструмент собирается один раз на пользователя и переиспользуется разными
запусками, поэтому `run_id` нельзя «зашить» в замыкание. Значение приходит из
`ContextVar`, который выставляет исполнитель на время чтения потока графа.
Вне запуска контекст пуст: инструмент обязан отказать, а не взять credential
другого запуска того же пользователя.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator

__all__ = ['current_run_id', 'run_credential_scope']

_CURRENT_RUN: ContextVar[str | None] = ContextVar('sisyphus_mcp_run_id', default=None)


def current_run_id() -> str | None:
    """Идентификатор запуска, в контексте которого исполняется инструмент."""
    value = _CURRENT_RUN.get()
    return value or None


@contextmanager
def run_credential_scope(run_id: str) -> Generator[None, None, None]:
    """Привязать MCP-credentials к запуску на время исполнения графа.

    Восстанавливаем previous-value, а не `Token`: async-генератор исполнителя
    может продвигаться из разных задач, и `ContextVar.reset(token)` тогда падает
    с «token was created in a different Context».
    """
    previous = _CURRENT_RUN.get()
    _CURRENT_RUN.set(run_id)
    try:
        yield
    finally:
        _CURRENT_RUN.set(previous)
