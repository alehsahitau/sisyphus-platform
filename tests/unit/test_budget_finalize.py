"""Тесты мягкого выхода из цикла: предупреждение и synthesis без инструментов."""

from __future__ import annotations

from typing import Any, cast

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage

from src.agent_core.agents import AgentCapabilities, build_main_middlewares
from src.agent_core.agents.middlewares.budget_finalize import (
    BUDGET_WARNING_INSTRUCTION,
    FINALIZE_INSTRUCTION,
    BudgetFinalizeMiddleware,
)
from src.agent_core.agents.middlewares.degraded import (
    consume_degraded_reason,
    mark_degraded,
    reset_degraded,
)
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


@pytest.fixture(autouse=True)
def _clean_degraded_signal() -> Any:
    """Не давать сигналу деградации протекать между тестами."""
    reset_degraded()
    yield
    reset_degraded()


def _model() -> ToolSupportingFakeModel:
    """Fake-модель, которая не вызывается: handler подменяет исполнение."""
    return ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))


def _request(*, count: int, with_tools: bool = True) -> ModelRequest[Any]:
    """Собрать `ModelRequest` с нужным счётчиком вызовов модели."""
    tools: list[Any] = [{'name': 'search_memory'}] if with_tools else []
    return ModelRequest(
        model=_model(),
        messages=[HumanMessage(content='Разбери задачу')],
        tools=tools,
        state=cast('Any', {'run_model_call_count': count}),
    )


def _handler(request: ModelRequest[Any]) -> ModelResponse[Any]:
    """Записать фактический запрос и вернуть фиктивный ответ."""
    captured.append(request)
    return ModelResponse(result=[AIMessage(content='ответ')])


captured: list[ModelRequest[Any]] = []


def test_warning_is_injected_at_fraction_of_limit() -> None:
    """На 70% лимита добавляется эфемерная подсказка, инструменты остаются."""
    captured.clear()
    middleware = BudgetFinalizeMiddleware(model_call_limit=10, warn_fraction=0.7)

    middleware.wrap_model_call(_request(count=7), _handler)

    request = captured[0]
    assert isinstance(request.messages[-1], HumanMessage)
    assert request.messages[-1].content == BUDGET_WARNING_INSTRUCTION
    assert request.tools
    assert consume_degraded_reason() is None


def test_no_warning_before_threshold_and_after_it() -> None:
    """Предупреждение не повторяется на каждом вызове и не появляется раньше порога."""
    middleware = BudgetFinalizeMiddleware(model_call_limit=10, warn_fraction=0.7)

    for count in (6, 8):
        captured.clear()
        middleware.wrap_model_call(_request(count=count), _handler)
        assert len(captured[0].messages) == 1
        assert captured[0].tools


def test_finalize_strips_tools_and_marks_degraded() -> None:
    """На предпоследнем вызове инструменты снимаются, run помечается `degraded`."""
    captured.clear()
    middleware = BudgetFinalizeMiddleware(model_call_limit=10)

    middleware.wrap_model_call(_request(count=9), _handler)

    request = captured[0]
    assert request.tools == []
    assert request.tool_choice is None
    assert request.messages[-1].content == FINALIZE_INSTRUCTION
    assert consume_degraded_reason() == 'budget_finalize'


def test_first_degraded_reason_wins() -> None:
    """Бюджетная финализация не перетирает корневую причину (например, `stuck_loop`)."""
    middleware = BudgetFinalizeMiddleware(model_call_limit=3)
    mark_degraded('stuck_loop')

    captured.clear()
    middleware.wrap_model_call(_request(count=2), _handler)

    assert consume_degraded_reason() == 'stuck_loop'


def test_limit_one_finalizes_immediately() -> None:
    """При лимите 1 инструменты недоступны сразу: synthesis — единственный ход."""
    captured.clear()
    middleware = BudgetFinalizeMiddleware(model_call_limit=1)

    middleware.wrap_model_call(_request(count=0), _handler)

    assert captured[0].tools == []
    assert consume_degraded_reason() == 'budget_finalize'


async def test_async_finalize_strips_tools() -> None:
    """Асинхронный путь ведёт себя так же, как синхронный."""
    captured.clear()
    middleware = BudgetFinalizeMiddleware(model_call_limit=5)

    async def _ahandler(request: ModelRequest[Any]) -> ModelResponse[Any]:
        captured.append(request)
        return ModelResponse(result=[AIMessage(content='ответ')])

    await middleware.awrap_model_call(_request(count=4), _ahandler)

    assert captured[0].tools == []
    assert consume_degraded_reason() == 'budget_finalize'


@pytest.mark.parametrize(
    ('limit', 'fraction'),
    [(0, 0.75), (-1, 0.75), (10, 0.0), (10, 1.0), (10, 1.5)],
)
def test_invalid_settings_are_rejected(limit: int, fraction: float) -> None:
    """Некорректные лимит/доля отвергаются на сборке, а не в рантайме."""
    with pytest.raises(ValueError, match=r'model_call_limit|warn_fraction'):
        BudgetFinalizeMiddleware(model_call_limit=limit, warn_fraction=fraction)


def test_builder_adds_finalize_after_limit() -> None:
    """Сборщик ставит финализатор сразу после лимитера и умеет его выключать."""
    caps = AgentCapabilities(model_call_limit=10)
    names = [item.name for item in build_main_middlewares(caps)]

    assert names.index('ModelCallLimitMiddleware') + 1 == names.index('BudgetFinalizeMiddleware')

    disabled = AgentCapabilities(model_call_limit=10, budget_finalize=False)
    assert 'BudgetFinalizeMiddleware' not in [item.name for item in build_main_middlewares(disabled)]

    unlimited = AgentCapabilities(model_call_limit=None)
    assert 'BudgetFinalizeMiddleware' not in [item.name for item in build_main_middlewares(unlimited)]
