"""Порты наблюдаемости для прикладного слоя.

Прикладной слой не импортирует `agent_core`/`infrastructure`; реальные
адаптеры (OpenTelemetry-контекст и `log_context`) передаёт composition root.
Без адаптера соответствующая наблюдаемость выключена, а бизнес-операция
продолжает работать.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence
    from contextlib import AbstractContextManager

__all__ = ['TraceContextFactory']


class TraceContextFactory(Protocol):
    """Фабрика контекста, привязывающего атрибуты к спанам и логам внутри блока."""

    def __call__(
        self,
        *,
        session_id: str = '',
        user_id: str = '',
        metadata: dict[str, Any] | None = None,
        tags: Sequence[str] | None = None,
        trace_parent: str | None = None,
    ) -> AbstractContextManager[None]:
        """Вернуть контекст-менеджер с атрибутами запуска.

        `trace_parent` — необязательный W3C traceparent родительского спана,
        которому должны быть подчинены созданные внутри спаны.
        """
        ...
