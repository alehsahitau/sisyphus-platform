"""Контекст текущего workspace-разговора для sandbox-backend.

Один скомпилированный граф `deepagents` обслуживает много разговоров, поэтому
backend не может «зашить» контейнер в конструктор. Workspace выбирается по
`conversation_id` из явного `workspace_scope` (executor/бенчмарк) либо из
LangGraph-конфига (`thread_id`/`conversation_id`), который доступен внутри
вызова инструмента.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Generator

__all__ = ['WorkspaceContext', 'current_workspace', 'workspace_scope']

_log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class WorkspaceContext:
    """Идентификаторы, определяющие постоянный workspace разговора."""

    conversation_id: str
    user_id: str = ''


_CURRENT_WORKSPACE: ContextVar[WorkspaceContext | None] = ContextVar('sisyphus_sandbox_workspace', default=None)


@contextmanager
def workspace_scope(conversation_id: str, user_id: str = '') -> Generator[None]:
    """Привязать workspace к разговору на время исполнения.

    Восстанавливается previous-value, а не `Token`: async-генератор может
    продвигаться из разных задач, и `reset(token)` тогда падает.
    """
    normalized = conversation_id.strip()
    previous = _CURRENT_WORKSPACE.get()
    _CURRENT_WORKSPACE.set(WorkspaceContext(normalized, user_id.strip()) if normalized else None)
    try:
        yield
    finally:
        _CURRENT_WORKSPACE.set(previous)


def current_workspace() -> WorkspaceContext | None:
    """Вернуть текущий workspace: явный scope, затем `thread_id` LangGraph."""
    explicit = _CURRENT_WORKSPACE.get()
    if explicit is not None:
        return explicit
    try:
        from langgraph.config import get_config  # noqa: PLC0415 - вне графа модуль не нужен

        config = get_config()
    except RuntimeError:
        _log.debug('workspace-контекст вне LangGraph недоступен')
        return None
    configurable = config.get('configurable', {}) if isinstance(config, dict) else {}
    if not isinstance(configurable, dict):
        return None
    conversation_id = str(configurable.get('thread_id') or configurable.get('conversation_id') or '').strip()
    if not conversation_id:
        return None
    return WorkspaceContext(conversation_id, str(configurable.get('user_id') or '').strip())
