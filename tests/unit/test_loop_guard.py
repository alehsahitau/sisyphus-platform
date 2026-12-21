"""Тесты защиты от циклов: повторяющийся вызов инструмента блокируется."""

from __future__ import annotations

import asyncio
import contextvars
import json
import threading
from types import SimpleNamespace
from typing import Any, cast

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.agent_core.agents.middlewares.budget_finalize import FINALIZE_INSTRUCTION, BudgetFinalizeMiddleware
from src.agent_core.agents.middlewares.degraded import (
    consume_degraded_reason,
    degraded_reason,
    mark_degraded,
    reset_degraded,
)
from src.agent_core.agents.middlewares.loop_guard import (
    DEFAULT_LOOP_THRESHOLD,
    LoopGuardMiddleware,
    loop_guard_counts,
    loop_guard_violations,
    reset_loop_guard,
)
from src.infrastructure.logging import clear_log_context
from tests.unit.agent_core._fakes import ToolSupportingFakeModel
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines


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
    thread_id: str = 'thread-1',
    scope: str = 'root',
    call_id: str = 'call-1',
) -> ToolCallRequest:
    """Собрать tool-request с детерминированным id и runtime."""
    return ToolCallRequest(
        tool_call={'name': name, 'args': args or {'section': 'summary'}, 'id': call_id, 'type': 'tool_call'},
        tool=None,
        state={},
        runtime=_runtime(thread_id=thread_id, run_id=run_id, scope=scope),
    )


def _handler(request: ToolCallRequest) -> ToolMessage:
    """Успешный ответ инструмента."""
    return ToolMessage(content='ok', tool_call_id=str(request.tool_call.get('id')), name='tool')


async def _ahandler(request: ToolCallRequest) -> ToolMessage:
    """Асинхронный успешный ответ инструмента."""
    return ToolMessage(content='ok', tool_call_id=str(request.tool_call.get('id')), name='tool')


def _capture_model_request(finalize: BudgetFinalizeMiddleware, *, count: int = 1) -> ModelRequest[Any]:
    """Прогнать `BudgetFinalizeMiddleware` и вернуть запрос, увиденный моделью."""
    captured: list[ModelRequest[Any]] = []

    def _handler_model(request: ModelRequest[Any]) -> ModelResponse[Any]:
        captured.append(request)
        return ModelResponse(result=[AIMessage(content='итог')])

    finalize.wrap_model_call(
        ModelRequest(
            model=ToolSupportingFakeModel(messages=iter([AIMessage(content='x')])),
            messages=[HumanMessage(content='продолжай')],
            tools=[{'name': 'search_memory'}],
            state=cast('Any', {'run_model_call_count': count}),
        ),
        _handler_model,
    )
    return captured[0]


def test_default_threshold_blocks_tenth_call_without_degradation() -> None:
    """Первые девять одинаковых вызовов исполняются, десятый блокируется без деградации."""
    guard = LoopGuardMiddleware()
    assert DEFAULT_LOOP_THRESHOLD == 10
    assert guard.threshold == 10
    request = _request()

    for _ in range(9):
        assert guard.wrap_tool_call(request, _handler).status == 'success'

    blocked = guard.wrap_tool_call(request, _handler)

    assert isinstance(blocked, ToolMessage)
    assert blocked.status == 'error'
    payload = json.loads(str(blocked.content))
    assert payload['error_code'] == 'loop_detected'
    assert payload['retryable'] is False
    assert payload['impact'] == 'high'
    assert payload['hint']
    assert payload['message'] == "Инструмент 'search_memory' вызван одинаково 10 раз; вызов заблокирован."
    assert payload['warnings'] == []
    assert payload['truncated'] is False
    assert payload['next_cursor'] is None
    assert payload['provenance'] == {}
    assert payload['artifact_ref'] is None
    assert degraded_reason() is None
    assert loop_guard_violations() == {('root', 'thread-1', 'run-1'): 1}


def test_first_block_keeps_tools_for_next_model_call() -> None:
    """После первой блокировки BudgetFinalize пропускает следующий вызов с инструментами."""
    guard = LoopGuardMiddleware(threshold=2)
    request = _request()
    assert guard.wrap_tool_call(request, _handler).status == 'success'
    blocked = guard.wrap_tool_call(request, _handler)
    assert isinstance(blocked, ToolMessage)
    assert blocked.status == 'error'
    assert degraded_reason() is None

    request_to_model = _capture_model_request(BudgetFinalizeMiddleware(model_call_limit=100))

    assert request_to_model.tools == [{'name': 'search_memory'}]
    assert all(message.content != FINALIZE_INSTRUCTION for message in request_to_model.messages)


def test_second_same_key_block_marks_stuck_loop_and_strips_tools() -> None:
    """Повторный блок того же ключа помечает `stuck_loop` и снимает инструменты."""
    guard = LoopGuardMiddleware(threshold=2)
    request = _request()
    assert guard.wrap_tool_call(request, _handler).status == 'success'
    assert guard.wrap_tool_call(request, _handler).status == 'error'
    assert degraded_reason() is None
    assert loop_guard_violations() == {('root', 'thread-1', 'run-1'): 1}

    second_block = guard.wrap_tool_call(request, _handler)

    assert isinstance(second_block, ToolMessage)
    assert second_block.status == 'error'
    assert 'одинаково 3 раз' in json.loads(str(second_block.content))['message']
    assert loop_guard_violations() == {('root', 'thread-1', 'run-1'): 2}
    assert list(loop_guard_counts().values()) == [3]
    assert degraded_reason() == 'stuck_loop'

    request_to_model = _capture_model_request(BudgetFinalizeMiddleware(model_call_limit=100))

    assert request_to_model.tools == []
    assert request_to_model.tool_choice is None
    assert request_to_model.messages[-1].content == FINALIZE_INSTRUCTION
    assert consume_degraded_reason() == 'stuck_loop'


def test_second_loop_key_in_same_scope_marks_stuck_loop() -> None:
    """Второй заблокированный вызов другого ключа в том же scope тоже даёт `stuck_loop`."""
    guard = LoopGuardMiddleware(threshold=2)
    first = _request(args={'offset': 0}, call_id='call-a')
    other = _request(args={'offset': 20}, call_id='call-b')

    assert guard.wrap_tool_call(first, _handler).status == 'success'
    assert guard.wrap_tool_call(first, _handler).status == 'error'
    assert degraded_reason() is None
    assert guard.wrap_tool_call(other, _handler).status == 'success'
    second_block = guard.wrap_tool_call(other, _handler)

    assert isinstance(second_block, ToolMessage)
    assert second_block.status == 'error'
    assert loop_guard_violations() == {('root', 'thread-1', 'run-1'): 2}
    assert degraded_reason() == 'stuck_loop'


@pytest.mark.parametrize('threshold', [2, 10])
def test_twenty_distinct_arguments_execute_without_loop_or_degradation(threshold: int) -> None:
    """Разные аргументы — новая работа: 20 разных вызовов не блокируются."""
    guard = LoopGuardMiddleware(threshold=threshold)
    requests = [
        _request(
            name='fetch_public_document',
            args={'url': f'https://example.com/doc/{index}'},
            call_id=f'call-{index}',
        )
        for index in range(20)
    ]

    for request in requests:
        assert guard.wrap_tool_call(request, _handler).status == 'success'

    assert degraded_reason() is None
    assert loop_guard_violations() == {}
    counts = loop_guard_counts()
    assert len(counts) == 20
    assert set(counts.values()) == {1}


@pytest.mark.parametrize(
    ('first_kwargs', 'second_kwargs'),
    [
        ({'run_id': 'run-a'}, {'run_id': 'run-b'}),
        ({'thread_id': 'thread-1'}, {'thread_id': 'thread-2'}),
    ],
    ids=('run', 'thread'),
)
def test_counters_and_violations_are_isolated_by_run_and_thread(
    first_kwargs: dict[str, Any],
    second_kwargs: dict[str, Any],
) -> None:
    """Одинаковые вызовы в разных запусках и тредах не складываются в один цикл."""
    guard = LoopGuardMiddleware(threshold=2)
    first = _request(**first_kwargs)
    second = _request(**second_kwargs)

    assert guard.wrap_tool_call(first, _handler).status == 'success'
    assert guard.wrap_tool_call(first, _handler).status == 'error'
    assert guard.wrap_tool_call(second, _handler).status == 'success'
    assert guard.wrap_tool_call(second, _handler).status == 'error'

    assert degraded_reason() is None
    assert len(loop_guard_violations()) == 2
    assert set(loop_guard_violations().values()) == {1}


def test_side_effect_tools_are_never_blocked() -> None:
    """`propose_memory`/`execute` защищены HITL и журналом, guard их не трогает."""
    guard = LoopGuardMiddleware(threshold=2, side_effect_tools=('propose_memory', 'execute'))

    for _ in range(3):
        assert guard.wrap_tool_call(_request(name='propose_memory'), _handler).status == 'success'

    assert loop_guard_counts() == {}
    assert loop_guard_violations() == {}
    assert consume_degraded_reason() is None


def test_allow_list_limits_guard_scope() -> None:
    """Явный allow-list защищает только перечисленные инструменты."""
    guard = LoopGuardMiddleware(threshold=2, tools=('search_memory',))

    guard.wrap_tool_call(_request(name='search_public_web'), _handler)
    assert guard.wrap_tool_call(_request(name='search_public_web'), _handler).status == 'success'
    assert loop_guard_counts() == {}
    assert loop_guard_violations() == {}


def test_invalid_threshold_is_rejected() -> None:
    """Порог меньше двух не имеет смысла: один вызов не является повтором."""
    with pytest.raises(ValueError, match='threshold'):
        LoopGuardMiddleware(threshold=1)


async def test_async_guard_blocks_and_degrades_on_second_violation() -> None:
    """Асинхронный путь: первый блок восстанавливаем, второй помечает `stuck_loop`."""
    guard = LoopGuardMiddleware(threshold=2)

    assert (await guard.awrap_tool_call(_request(), _ahandler)).status == 'success'
    first_block = await guard.awrap_tool_call(_request(), _ahandler)
    assert isinstance(first_block, ToolMessage)
    assert first_block.status == 'error'
    assert degraded_reason() is None

    second_block = await guard.awrap_tool_call(_request(), _ahandler)
    assert isinstance(second_block, ToolMessage)
    assert second_block.status == 'error'
    assert consume_degraded_reason() == 'stuck_loop'


async def test_parallel_runs_reset_only_their_own_signals() -> None:
    """Сброс одного запуска не стирает счётчики и причину другого."""
    reset_degraded()
    reset_loop_guard()
    guard = LoopGuardMiddleware(threshold=10)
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


async def test_counters_and_violations_survive_child_asyncio_tasks() -> None:
    """Счётчики и нарушения видны из родителя, когда tool-call идёт в дочерней задаче."""
    guard = LoopGuardMiddleware(threshold=2)

    first = await asyncio.create_task(guard.awrap_tool_call(_request(), _ahandler))
    assert first.status == 'success'
    first_block = await asyncio.create_task(guard.awrap_tool_call(_request(), _ahandler))
    assert isinstance(first_block, ToolMessage)
    assert first_block.status == 'error'
    assert degraded_reason() is None
    assert loop_guard_violations() == {('root', 'thread-1', 'run-1'): 1}

    second_block = await asyncio.create_task(guard.awrap_tool_call(_request(), _ahandler))
    assert isinstance(second_block, ToolMessage)
    assert second_block.status == 'error'
    assert consume_degraded_reason() == 'stuck_loop'


def test_parallel_blocked_calls_in_same_batch_share_violation_counter() -> None:
    """Два параллельных заблокированных вызова в одном батче дают второй violation и `stuck_loop`."""
    guard = LoopGuardMiddleware(threshold=2)
    request = _request()
    assert guard.wrap_tool_call(request, _handler).status == 'success'

    barrier = threading.Barrier(2)
    results: list[Any] = [None, None]

    def _worker(index: int) -> None:
        barrier.wait()
        results[index] = guard.wrap_tool_call(request, _handler)

    contexts = [contextvars.copy_context(), contextvars.copy_context()]
    threads = [threading.Thread(target=contexts[index].run, args=(_worker, index)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    messages = [cast('ToolMessage', item) for item in results]
    assert all(isinstance(item, ToolMessage) for item in results)
    assert all(item.status == 'error' for item in messages)
    assert [json.loads(str(item.content))['error_code'] for item in messages] == [
        'loop_detected',
        'loop_detected',
    ]
    assert loop_guard_violations() == {('root', 'thread-1', 'run-1'): 2}
    assert degraded_reason() == 'stuck_loop'


def test_stuck_loop_forces_budget_finalize() -> None:
    """Второй заблокированный вызов заставляет следующий вызов модели идти без инструментов."""
    guard = LoopGuardMiddleware(threshold=2)
    request = _request()
    guard.wrap_tool_call(request, _handler)
    guard.wrap_tool_call(request, _handler)
    guard.wrap_tool_call(request, _handler)
    assert degraded_reason() == 'stuck_loop'

    request_to_model = _capture_model_request(BudgetFinalizeMiddleware(model_call_limit=100))

    assert request_to_model.tools == []
    assert request_to_model.messages[-1].content == FINALIZE_INSTRUCTION
    assert consume_degraded_reason() == 'stuck_loop'


def test_subagent_scope_does_not_share_parent_counters() -> None:
    """Одинаковые вызовы в саб-агенте не расходуют счётчик и нарушения родителя."""
    guard = LoopGuardMiddleware(threshold=2)
    child = _request(scope='subagent:quality_reviewer', call_id='call-child')
    parent = _request(call_id='call-parent')

    assert guard.wrap_tool_call(child, _handler).status == 'success'
    assert guard.wrap_tool_call(child, _handler).status == 'error'
    assert degraded_reason() is None
    assert guard.wrap_tool_call(parent, _handler).status == 'success'
    assert guard.wrap_tool_call(parent, _handler).status == 'error'
    assert degraded_reason() is None
    assert loop_guard_violations() == {
        ('subagent:quality_reviewer', 'thread-1', 'run-1'): 1,
        ('root', 'thread-1', 'run-1'): 1,
    }

    assert guard.wrap_tool_call(parent, _handler).status == 'error'
    assert degraded_reason() == 'stuck_loop'


def test_reset_loop_guard_clears_counts_and_violations() -> None:
    """Сброс перед новым запуском очищает счётчики точных вызовов и нарушения."""
    guard = LoopGuardMiddleware(threshold=2)
    request = _request()
    guard.wrap_tool_call(request, _handler)
    guard.wrap_tool_call(request, _handler)
    assert loop_guard_counts()
    assert loop_guard_violations() == {('root', 'thread-1', 'run-1'): 1}

    reset_loop_guard()

    assert loop_guard_counts() == {}
    assert loop_guard_violations() == {}
    assert degraded_reason() is None
    assert guard.wrap_tool_call(request, _handler).status == 'success'
    assert degraded_reason() is None


def test_block_log_is_safe_and_reports_violation_fields() -> None:
    """WARNING о блокировке несёт только безопасные поля и счётчик нарушений."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    guard = LoopGuardMiddleware(threshold=2)
    sensitive_arg = 'user@example.com'
    request = _request(args={'query': sensitive_arg})

    guard.wrap_tool_call(request, _handler)
    guard.wrap_tool_call(request, _handler)
    guard.wrap_tool_call(request, _handler)

    records = [
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'обнаружен цикл повторных вызовов инструмента: вызов заблокирован'
    ]
    assert len(records) == 2
    first, second = records
    assert first['level'] == 'WARNING'
    assert first['tool'] == 'search_memory'
    assert first['scope'] == 'root'
    assert first['repeat_count'] == 2
    assert first['threshold'] == 2
    assert first['violation_count'] == 1
    assert len(first['args_digest']) == 16
    assert all(character in '0123456789abcdef' for character in first['args_digest'])
    assert second['violation_count'] == 2
    for forbidden in ('repeat_kind', 'name_repeat_count', 'varied_threshold'):
        assert forbidden not in first
    assert sensitive_arg not in buf.getvalue()
