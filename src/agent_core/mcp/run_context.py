"""Контекст текущего запуска для run-scoped MCP-credentials и ссылок результатов.

Инструмент собирается один раз на пользователя или в общем реестре и
переиспользуется разными запусками, поэтому `run_id` и владелец нельзя
«зашить» в замыкание общего инструмента. Значения приходят из `ContextVar`,
который выставляет исполнитель на время чтения потока графа, а `owner_id`
дополнительно подтверждается из `RunnableConfig['configurable']['user_id']`.
Вне запуска контекст пуст: инструмент обязан отказать, а не взять credential
или фрагмент результата другого запуска или владельца.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Generator

__all__ = [
    'MCPResultScope',
    'current_run_id',
    'current_run_owner',
    'resolve_active_run_scope',
    'run_credential_scope',
]

_CURRENT_RUN: ContextVar[str | None] = ContextVar('sisyphus_mcp_run_id', default=None)
_CURRENT_OWNER: ContextVar[str | None] = ContextVar('sisyphus_mcp_run_owner', default=None)


@dataclass(frozen=True, slots=True)
class MCPResultScope:
    """Проверенная область активного запуска и владельца для ссылок результатов MCP."""

    run_id: str
    owner_id: str


def current_run_id() -> str | None:
    """Идентификатор запуска, в контексте которого исполняется инструмент."""
    value = _CURRENT_RUN.get()
    return value or None


def current_run_owner() -> str | None:
    """Идентификатор владельца текущего запуска, если явно привязан в `ContextVar`."""
    value = _CURRENT_OWNER.get()
    return value or None


def _non_empty_str(raw: object) -> str | None:
    """Вернуть непустую строку без краевых пробелов либо `None`."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    return cleaned or None


def resolve_active_run_scope(
    config: Mapping[str, Any] | None = None,
    *,
    expected_owner: str | None = None,
) -> MCPResultScope | None:
    """Разрешить проверенную область `(run_id, owner_id)` активного запуска.

    Требует активного `run_credential_scope` (`current_run_id() != None`):
    даже сохранённый `RunnableConfig` вне активного запуска не открывает
    доступ. Если одновременно заданы `ContextVar`, `RunnableConfig` и/или
    `expected_owner`, любые расхождения приводят к fail-closed (`None`).

    Args:
        config: `RunnableConfig` текущего вызова инструмента.
        expected_owner: Владелец, закреплённый за per-user графом, если есть.

    Returns:
        `MCPResultScope(run_id, owner_id)` либо `None`, если активного контекста
        нет или источники противоречат друг другу.
    """
    ctx_run = _non_empty_str(current_run_id())
    if ctx_run is None:
        return None
    configurable = config.get('configurable') if isinstance(config, Mapping) else None
    cfg_run = _non_empty_str(configurable.get('run_id')) if isinstance(configurable, Mapping) else None
    if cfg_run is not None and cfg_run != ctx_run:
        return None

    ctx_owner = _non_empty_str(current_run_owner())
    cfg_owner = _non_empty_str(configurable.get('user_id')) if isinstance(configurable, Mapping) else None
    bound_owner = _non_empty_str(expected_owner)

    candidates = [owner for owner in (ctx_owner, cfg_owner, bound_owner) if owner is not None]
    if not candidates:
        return None
    first = candidates[0]
    if any(candidate != first for candidate in candidates[1:]):
        return None
    return MCPResultScope(run_id=ctx_run, owner_id=first)


@contextmanager
def run_credential_scope(run_id: str, *, owner_id: str | None = None) -> Generator[None]:
    """Привязать MCP-credentials и область ссылок к запуску на время исполнения графа.

    Восстанавливаем previous-value, а не `Token`: async-генератор исполнителя
    может продвигаться из разных задач, и `ContextVar.reset(token)` тогда падает
    с «token was created in a different Context».
    """
    previous_run = _CURRENT_RUN.get()
    previous_owner = _CURRENT_OWNER.get()
    _CURRENT_RUN.set(run_id)
    _CURRENT_OWNER.set(owner_id)
    try:
        yield
    finally:
        _CURRENT_RUN.set(previous_run)
        _CURRENT_OWNER.set(previous_owner)
