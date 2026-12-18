"""Терминальные хуки запуска и изолированный композит.

Несколько подсистем реагируют на финал запуска (цели, исследовательские
задачи). Композит вызывает каждый хук независимо: сбой одного логируется и не
отменяет остальные и уже зафиксированный финал запуска.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.runs.dto import RunRecord

__all__ = ['CompositeRunTerminalHook', 'RunTerminalHookPort']

_log = logging.getLogger(__name__)


@runtime_checkable
class RunTerminalHookPort(Protocol):
    """Реакция на терминальный статус запуска."""

    async def on_run_terminal(
        self,
        record: RunRecord,
        *,
        tokens: int = 0,
        cost_usd: float | None = None,
        wall_sec: int = 0,
        charge: bool = True,
    ) -> None:
        """Обновить своё состояние по финалу запуска."""
        ...


class CompositeRunTerminalHook:
    """Вызывать хуки по очереди с изоляцией исключений."""

    def __init__(self, hooks: Sequence[RunTerminalHookPort] = ()) -> None:
        """Запомнить хуки в порядке вызова."""
        self._hooks = tuple(hooks)

    @property
    def hooks(self) -> tuple[RunTerminalHookPort, ...]:
        """Вернуть подключённые хуки в порядке вызова."""
        return self._hooks

    @property
    def empty(self) -> bool:
        """Вернуть `True`, если хуков нет."""
        return not self._hooks

    async def on_run_terminal(
        self,
        record: RunRecord,
        *,
        tokens: int = 0,
        cost_usd: float | None = None,
        wall_sec: int = 0,
        charge: bool = True,
    ) -> None:
        """Вызвать каждый хук; ошибка одного не прерывает остальные."""
        for hook in self._hooks:
            try:
                await hook.on_run_terminal(
                    record,
                    tokens=tokens,
                    cost_usd=cost_usd,
                    wall_sec=wall_sec,
                    charge=charge,
                )
            except Exception as exc:  # noqa: BLE001 - хук не должен ломать финал и другие хуки
                _log.warning(
                    'терминальный хук запуска завершился ошибкой',
                    extra={
                        'run_id': record.run_id,
                        'hook': type(hook).__name__,
                        'error_type': type(exc).__name__,
                    },
                )
