"""Тесты защиты от циклов: повторяющийся вызов инструмента блокируется."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.agent_core.agents.middlewares.budget_finalize import FINALIZE_INSTRUCTION, BudgetFinalizeMiddleware
from src.agent_core.agents.middlewares.degraded import consume_degraded_reason, mark_degraded, reset_degraded
from src.agent_core.agents.middlewares.loop_guard import (
    LoopGuardMiddleware,
    loop_guard_counts,
    loop_guard_name_counts,
    reset_loop_guard,
)
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


@pytest.fixture(autouse=True)
def _clean_state() -> Any:
    """Изолировать счётчики и сигнал деградации между тестами."""
    reset_degraded()
    reset_loop_guard()
    yield
    reset_degraded()
    reset_loop_guard()


def _runtime(*, thread_id: str = 'thread-1', run_id: str = 'run-1', scope: str = 'root') -> Any:
    """Минимальный runtime с `configurable`, как в LangGraph."""
    return SimpleNamespace(config={'configurable': {'thread_id': thread_id, 'run_id': run_id, 'agent_scope': scope}})


def _request(
    *,
    name: str = 'search_memory',
    args: dict[str, Any] | None = None,
    run_id: str = 'run-1',
    scope: str = 'root',
    call_id: str = 'call-1',
) -> ToolCallRequest:
    """Собрать tool-request с детерминированным id и runtime."""
    return ToolCallRequest(
        tool_call={'name': name, 'args': args or {'section': 'summary'}, 'id': call_id, 'type': 'tool_call'},
        tool=None,
        state={},
        runtime=_runtime(run_id=run_id, scope=scope),
    )


def _handler(request: ToolCallRequest) -> ToolMessage:
    """Успешный ответ инструмента."""
    return ToolMessage(content='ok', tool_call_id=str(request.tool_call.get('id')), name='tool')


def test_fifth_identical_call_is_blocked() -> None:
    """Первые четыре вызова исполняются, пятый блокируется с envelope `loop_detected`."""
    guard = LoopGuardMiddleware(threshold=5)
    request = _request()

    for _ in range(4):
        assert guard.wrap_tool_call(request, _handler).status == 'success'

    blocked = guard.wrap_tool_call(request, _handler)

    assert isinstance(blocked, ToolMessage)
    assert blocked.status == 'error'
    payload = json.loads(str(blocked.content))
    assert payload['error_code'] == 'loop_detected'
    assert payload['retryable'] is False
    assert payload['hint']
    assert consume_degraded_reason() == 'stuck_loop'


def test_different_arguments_are_not_a_loop() -> None:
    """Смена аргументов — это новая работа, а не цикл."""
    guard = LoopGuardMiddleware(threshold=2)

    first = guard.wrap_tool_call(_request(args={'offset': 0}), _handler)
    second = guard.wrap_tool_call(_request(args={'offset': 20}), _handler)

    assert first.status == 'success'
    assert second.status == 'success'
    assert consume_degraded_reason() is None


def test_varied_cycle_is_blocked_by_name_threshold() -> None:
    """Один инструмент с разными аргументами ловится по имени на пороге `threshold * 3`."""
    guard = LoopGuardMiddleware(threshold=2)

    for index in range(5):
        assert guard.wrap_tool_call(_request(args={'offset': index * 10}), _handler).status == 'success'

    blocked = guard.wrap_tool_call(_request(args={'offset': 999}), _handler)

    assert isinstance(blocked, ToolMessage)
    assert blocked.status == 'error'
    payload = json.loads(str(blocked.content))
    assert payload['error_code'] == 'loop_detected'
    assert 'разными аргументами' in payload['message']
    assert consume_degraded_reason() == 'stuck_loop'
    assert loop_guard_name_counts()


def test_varied_cycle_does_not_mix_with_exact_counter() -> None:
    """Точный и вариативный счётчики независимы: однообразный повтор блокируется раньше."""
    guard = LoopGuardMiddleware(threshold=3)

    guard.wrap_tool_call(_request(args={'offset': 0}), _handler)
    guard.wrap_tool_call(_request(args={'offset': 0}), _handler)
    blocked = guard.wrap_tool_call(_request(args={'offset': 0}), _handler)

    assert isinstance(blocked, ToolMessage)
    payload = json.loads(str(blocked.content))
    assert 'одинаково 3 раз' in payload['message']


def test_counters_are_isolated_by_run() -> None:
    """Одинаковые вызовы в разных запусках не складываются в один цикл."""
    guard = LoopGuardMiddleware(threshold=2)

    assert guard.wrap_tool_call(_request(run_id='run-1'), _handler).status == 'success'
    assert guard.wrap_tool_call(_request(run_id='run-2'), _handler).status == 'success'
    assert consume_degraded_reason() is None


def test_side_effect_tools_are_never_blocked() -> None:
    """`propose_cv_patch`/`execute` защищены HITL и журналом, guard их не трогает."""
    guard = LoopGuardMiddleware(threshold=2, side_effect_tools=('propose_cv_patch', 'execute'))

    for _ in range(3):
        assert guard.wrap_tool_call(_request(name='propose_cv_patch'), _handler).status == 'success'

    assert loop_guard_counts() == {}
    assert consume_degraded_reason() is None


def test_allow_list_limits_guard_scope() -> None:
    """Явный allow-list защищает только перечисленные инструменты."""
    guard = LoopGuardMiddleware(threshold=2, tools=('search_memory',))

    guard.wrap_tool_call(_request(name='search_public_web'), _handler)
    assert guard.wrap_tool_call(_request(name='search_public_web'), _handler).status == 'success'
    assert loop_guard_counts() == {}


def test_invalid_threshold_is_rejected() -> None:
    """Порог меньше двух не имеет смысла: один вызов не является повтором."""
    with pytest.raises(ValueError, match='threshold'):
        LoopGuardMiddleware(threshold=1)


async def test_async_guard_blocks_too() -> None:
    """Асинхронный путь блокирует на том же пороге."""
    guard = LoopGuardMiddleware(threshold=2)

    async def _ahandler(request: ToolCallRequest) -> ToolMessage:
        return ToolMessage(content='ok', tool_call_id='call-1', name='tool')

    await guard.awrap_tool_call(_request(), _ahandler)
    blocked = await guard.awrap_tool_call(_request(), _ahandler)

    assert isinstance(blocked, ToolMessage)
    assert blocked.status == 'error'
    assert consume_degraded_reason() == 'stuck_loop'


async def test_parallel_runs_reset_only_their_own_signals() -> None:
    """Сброс одного запуска не стирает счётчики и причину другого."""
    reset_degraded()
    reset_loop_guard()
    guard = LoopGuardMiddleware(threshold=5)
    first_done = asyncio.Event()
    reset_done = asyncio.Event()

    async def _run_a() -> tuple[str | None, dict[str, int]]:
        reset_degraded()
        reset_loop_guard()
        guard.wrap_tool_call(_request(run_id='run-a'), _handler)
        mark_degraded('stuck_loop')
        first_done.set()
        await reset_done.wait()
        return consume_degraded_reason(), loop_guard_counts()

    async def _run_b() -> tuple[str | None, dict[str, int]]:
        await first_done.wait()
        reset_degraded()
        reset_loop_guard()
        mark_degraded('budget_finalize')
        reset_done.set()
        return consume_degraded_reason(), loop_guard_counts()

    first, second = await asyncio.gather(_run_a(), _run_b())

    assert first[0] == 'stuck_loop'
    assert first[1]
    assert second[0] == 'budget_finalize'
    assert second[1] == {}


async def test_counters_survive_child_asyncio_tasks() -> None:
    """Счётчик не теряется, когда LangSmith выполняет tool-call в дочерней задаче."""
    reset_loop_guard()
    guard = LoopGuardMiddleware(threshold=2)

    async def _ahandler(request: ToolCallRequest) -> ToolMessage:
        return ToolMessage(content='ok', tool_call_id='call-1', name='tool')

    await asyncio.create_task(guard.awrap_tool_call(_request(), _ahandler))
    blocked = await asyncio.create_task(guard.awrap_tool_call(_request(), _ahandler))

    assert isinstance(blocked, ToolMessage)
    assert blocked.status == 'error'


def test_stuck_loop_forces_budget_finalize() -> None:
    """Обнаруженный цикл заставляет следующий вызов модели идти без инструментов."""
    guard = LoopGuardMiddleware(threshold=2)
    guard.wrap_tool_call(_request(), _handler)
    guard.wrap_tool_call(_request(), _handler)

    captured: list[ModelRequest[Any]] = []

    def _handler_model(request: ModelRequest[Any]) -> ModelResponse[Any]:
        captured.append(request)
        return ModelResponse(result=[AIMessage(content='итог')])

    finalize = BudgetFinalizeMiddleware(model_call_limit=100)
    finalize.wrap_model_call(
        ModelRequest(
            model=ToolSupportingFakeModel(messages=iter([AIMessage(content='x')])),
            messages=[HumanMessage(content='продолжай')],
            tools=[{'name': 'search_memory'}],
            state=cast('Any', {'run_model_call_count': 1}),
        ),
        _handler_model,
    )

    assert captured[0].tools == []
    assert captured[0].messages[-1].content == FINALIZE_INSTRUCTION
    assert consume_degraded_reason() == 'stuck_loop'


def test_subagent_scope_does_not_share_parent_counters() -> None:
    """Одинаковые вызовы в саб-агенте не расходуют счётчик повторов родителя."""
    guard = LoopGuardMiddleware(threshold=2)

    child = _request(scope='subagent:cv_quality_reviewer', call_id='call-child')
    parent = _request(call_id='call-parent')

    assert guard.wrap_tool_call(child, _handler).status == 'success'
    assert guard.wrap_tool_call(parent, _handler).status == 'success'
    assert consume_degraded_reason() is None
