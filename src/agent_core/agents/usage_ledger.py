"""Run-scoped мост к учёту usage вложенных графов (ревьюер, воркеры).

Графы собираются один раз и живут в реестре, поэтому callback нельзя передать
в конструктор: исполнитель выставляет ledger текущего запуска через ContextVar,
а вложенный граф пишет usage сообщений в него. Сброс — previous-value, а не
`ContextVar.reset(token)`: async-генератор исполняется в разных задачах.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Literal, Protocol

__all__ = [
    'SubagentUsageScope',
    'UsageLedgerRecorder',
    'bind_usage_ledger',
    'current_usage_ledger',
    'reset_usage_ledger',
]

type SubagentUsageScope = Literal['root', 'subagent']


class UsageLedgerRecorder(Protocol):
    """Приёмник usage вложенного графа в ledger текущего запуска."""

    def record_message(
        self,
        message: Any,
        *,
        provider: str,
        model: str,
        scope: SubagentUsageScope = 'root',
        source: Any = None,
    ) -> bool:
        """Учесть usage сообщения; `False` — сообщение уже учтено или usage нет."""
        ...


_USAGE_LEDGER: ContextVar[UsageLedgerRecorder | None] = ContextVar(
    'sisyphus_usage_ledger',
    default=None,
)


def current_usage_ledger() -> UsageLedgerRecorder | None:
    """Вернуть ledger, привязанный исполнителем к текущему запуску."""
    return _USAGE_LEDGER.get()


def bind_usage_ledger(ledger: UsageLedgerRecorder | None) -> UsageLedgerRecorder | None:
    """Привязать ledger запуска и вернуть previous-value для восстановления."""
    previous = _USAGE_LEDGER.get()
    _USAGE_LEDGER.set(ledger)
    return previous


def reset_usage_ledger(previous: UsageLedgerRecorder | None) -> None:
    """Восстановить previous-value; token-reset не переживает смену Context."""
    _USAGE_LEDGER.set(previous)
