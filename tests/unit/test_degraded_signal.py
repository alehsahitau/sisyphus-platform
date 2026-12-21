"""Тесты сигнала деградации harness-а (усечённый ответ не маскируется под успех)."""

from __future__ import annotations

import asyncio
from typing import Any

from langchain.agents.middleware import (
    ModelCallLimitMiddleware as _BaseModelCallLimit,
    ToolCallLimitMiddleware as _BaseToolCallLimit,
)

from src.agent_core.agents.middlewares.degraded import (
    consume_degraded_reason,
    degraded_reason,
    mark_degraded,
    reset_degraded,
)
from src.agent_core.agents.middlewares.model_call_limit import create_model_call_limit_middleware
from src.agent_core.agents.middlewares.tool_call_limit import create_tool_call_limit_middleware


def test_signal_is_consumed_once() -> None:
    """`consume_degraded_reason` отдаёт причину один раз и сбрасывает её."""
    reset_degraded()
    assert degraded_reason() is None

    mark_degraded('model_call_limit')
    assert degraded_reason() == 'model_call_limit'
    assert consume_degraded_reason() == 'model_call_limit'
    assert consume_degraded_reason() is None


async def test_signal_survives_child_asyncio_task() -> None:
    """Причина видна executor'у, даже если middleware писал её в дочерней задаче.

    LangSmith-инструментация LangChain оборачивает вызовы в `asyncio.create_task`;
    `ContextVar.set` внутри такой задачи не вернулся бы в родителя, поэтому
    хранится мутабельная ячейка.
    """
    reset_degraded()

    async def _mark() -> None:
        mark_degraded('budget_finalize')

    await asyncio.create_task(_mark())

    assert consume_degraded_reason() == 'budget_finalize'


def test_model_call_limit_marks_degradation(monkeypatch: Any) -> None:
    """Предохранитель вызовов модели помечает запуск как деградировавший."""
    reset_degraded()
    middleware = create_model_call_limit_middleware(run_limit=1, exit_behavior='end')

    monkeypatch.setattr(_BaseModelCallLimit, 'before_model', lambda self, state, runtime: {'jump_to': 'end'})

    result = middleware.before_model({}, None)  # ty: ignore[invalid-argument-type]  # middleware не использует runtime в этом тесте

    assert result == {'jump_to': 'end'}
    assert degraded_reason() == 'model_call_limit'
    reset_degraded()


def test_tool_call_limit_marks_degradation(monkeypatch: Any) -> None:
    """Блокировка лишних вызовов инструмента тоже означает усечённый результат."""
    reset_degraded()
    middleware = create_tool_call_limit_middleware(run_limit=1, exit_behavior='continue')

    monkeypatch.setattr(_BaseToolCallLimit, 'after_model', lambda self, state, runtime: {'messages': []})

    middleware.after_model({}, None)  # ty: ignore[invalid-argument-type]  # middleware не использует runtime в этом тесте

    assert degraded_reason() == 'tool_call_limit'
    reset_degraded()
