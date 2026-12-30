"""Тесты последнего окна контекста, разделения с `usage`, фильтрации summary и executor `/compact`."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

from src.agent_core.agents.middlewares.compaction_control import (
    MANUAL_COMPACTION_CONFIG_KEY,
    ManualCompactionOutcome,
    record_compaction_result,
    record_summary_model_usage,
    reset_compaction_result,
)
from src.application.events import EventKind, RunStatus
from src.application.shared.dto import RunRequest
from src.application.shared.ports import ResumeRequest
from src.infrastructure.agent_runtime.context_snapshot import build_context_snapshot_payload, summary_usage_scope
from src.infrastructure.agent_runtime.executor import RegistryRunExecutor
from src.infrastructure.agent_runtime.projection import _ProjectionAccumulator
from src.infrastructure.agent_runtime.terminal_sequence import terminal_sequence
from src.infrastructure.agent_runtime.usage import LatestContextUsage, UsageLedger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def test_usage_ledger_keeps_latest_root_context_separate_from_cumulative_totals() -> None:
    """`latest_root_context` хранит последний вызов корня, а не сумму, seed или субагента."""
    ledger = UsageLedger()
    # Предварительный seed (resume) НЕ становится оценкой текущего окна.
    ledger.seed_root_usage('openai', 'gpt-5', {'input_tokens': 99_000, 'output_tokens': 1_000, 'total_tokens': 100_000})
    assert ledger.latest_root_context is None

    # Первый вызов корня с явным cache_read=0.
    msg1 = AIMessage(
        content='step 1',
        id='ai-1',
        usage_metadata={
            'input_tokens': 12_000,
            'output_tokens': 300,
            'total_tokens': 12_300,
            'input_token_details': {'cache_read': 0},
        },
        response_metadata={'model_name': 'gpt-5-2026-04-01'},
    )
    ledger.record_message(msg1, provider='openai', model='gpt-5', scope='root')
    assert ledger.latest_root_context == LatestContextUsage(
        input_tokens=12_000,
        cache_read_tokens=0,
        provider='openai',
        model='gpt-5-2026-04-01',
    )

    # Субагент и служебное сообщение суммаризации НЕ перетирают контекст корневой модели.
    sub_msg = AIMessage(
        content='sub',
        id='sub-1',
        usage_metadata={'input_tokens': 4_000, 'output_tokens': 100, 'total_tokens': 4_100},
    )
    ledger.record_message(sub_msg, provider='openai', model='gpt-5-mini', scope='subagent')

    sum_msg = AIMessage(
        content='summary',
        id='sum-1',
        additional_kwargs={'lc_source': 'summarization'},
        usage_metadata={'input_tokens': 80_000, 'output_tokens': 500, 'total_tokens': 80_500},
    )
    ledger.record_message(sum_msg, provider='openai', model='gpt-5', scope='root')
    assert ledger.latest_root_context.input_tokens == 12_000

    # Второй вызов корня после сжатия: latest уменьшился, а cumulative вырос!
    msg2 = AIMessage(
        content='step 2',
        id='ai-2',
        usage_metadata={
            'input_tokens': 5_400,
            'output_tokens': 200,
            'total_tokens': 5_600,
            'input_token_details': {'cache_read': 2_100},
        },
    )
    ledger.record_message(msg2, provider='openai', model='gpt-5', scope='root')

    assert ledger.latest_root_context == LatestContextUsage(
        input_tokens=5_400,
        cache_read_tokens=2_100,
        provider='openai',
        model='gpt-5',
    )
    # Cumulative не смешался с latest.
    assert ledger.input_tokens == 99_000 + 12_000 + 4_000 + 80_000 + 5_400


def test_projection_filters_summarization_chunks_and_resolves_model_window() -> None:
    """Чанки `lc_source='summarization'` / `langsmith:nostream` не попадают в delta и контекст."""
    ledger = UsageLedger()
    acc = _ProjectionAccumulator(
        provider='openai',
        model_name='gpt-5',
        context_window=200_000,
        usage_ledger=ledger,
    )

    sum_chunk = AIMessageChunk(
        content='Секретный поток сводки',
        id='sum-chunk-1',
        additional_kwargs={'reasoning_content': 'мысли суммаризатора'},
        usage_metadata={'input_tokens': 77_000, 'output_tokens': 100, 'total_tokens': 77_100},
    )
    assert acc.events_for('messages', (sum_chunk, {'lc_source': 'summarization'})) == []
    assert acc.events_for('messages', (sum_chunk, {'tags': ['langsmith:nostream']})) == []
    assert acc.streamed_text == ''
    assert acc.model_call_count == 0
    assert ledger.latest_root_context is None

    # Обычный чанк с датированным id той же модели сохраняет context_window.
    dated_chunk = AIMessageChunk(
        content='Ответ',
        id='root-chunk-1',
        usage_metadata={'input_tokens': 10_000, 'output_tokens': 50, 'total_tokens': 10_050},
        response_metadata={'model_name': 'gpt-5-2026-04-01'},
    )
    events = acc.events_for('messages', (dated_chunk, {}))
    assert [e.kind for e in events] == [EventKind.MESSAGE_DELTA]
    snap = acc.context_snapshot_payload()
    assert snap is not None
    assert snap['input_tokens'] == 10_000
    assert snap['context_window'] == 200_000
    assert snap['cache_read_tokens'] is None  # неизвестное остаётся None, не считается нулём

    # Fallback на другую модель сбрасывает окно в неизвестное (`None`), но оставляет факт модели.
    fallback_snap = build_context_snapshot_payload(
        latest=LatestContextUsage(
            input_tokens=8_000,
            cache_read_tokens=None,
            provider='anthropic',
            model='claude-haiku-4-5',
        ),
        provider='openai',
        model_name='gpt-5',
        context_window=200_000,
    )
    assert fallback_snap == {
        'input_tokens': 8_000,
        'context_window': None,
        'cache_read_tokens': None,
        'provider': 'anthropic',
        'model': 'claude-haiku-4-5',
    }

    # Варианты того же семейства (`mini`, смена минорной версии) НЕ считаются той же моделью.
    for configured, actual in (
        ('gpt-5', 'gpt-5-mini'),
        ('gpt-4o', 'gpt-4o-mini'),
        ('gpt-4o-mini', 'gpt-4o'),
        ('claude-sonnet-4', 'claude-sonnet-4-5'),
    ):
        variant_snap = build_context_snapshot_payload(
            latest=LatestContextUsage(input_tokens=5_000, cache_read_tokens=None, provider='openai', model=actual),
            provider='openai',
            model_name=configured,
            context_window=200_000,
        )
        assert variant_snap is not None
        assert variant_snap['context_window'] is None

    # Датированные/версионные суффиксы (`-YYYYMMDD`, `-YYYY-MM-DD`, `-latest`, `@...`) сохраняют окно.
    for configured, actual in (
        ('claude-sonnet-4', 'claude-sonnet-4-20250514'),
        ('gpt-5', 'gpt-5-latest'),
        ('gpt-5', 'gpt-5@20260401'),
    ):
        dated_snap = build_context_snapshot_payload(
            latest=LatestContextUsage(input_tokens=5_000, cache_read_tokens=None, provider='openai', model=actual),
            provider='openai',
            model_name=configured,
            context_window=200_000,
        )
        assert dated_snap is not None
        assert dated_snap['context_window'] == 200_000


def test_terminal_sequence_attaches_context_and_compaction_separate_from_usage() -> None:
    """`run.terminal` несёт `context` отдельно от суммарного `usage`, без текста фокуса."""
    reset_compaction_result()
    ledger = UsageLedger()
    acc = _ProjectionAccumulator(
        provider='openai',
        model_name='gpt-5',
        context_window=128_000,
        usage_ledger=ledger,
    )
    acc.last_text = 'Итоговый ответ'
    msg = AIMessage(
        content='Итоговый ответ',
        id='ai-final',
        usage_metadata={
            'input_tokens': 16_000,
            'output_tokens': 400,
            'total_tokens': 16_400,
            'input_token_details': {'cache_read': 4_000},
        },
    )
    ledger.record_message(msg, provider='openai', model='gpt-5', scope='root')
    record_compaction_result(
        ManualCompactionOutcome(
            request_id='run-term',
            status='compacted',
            messages_compacted=6,
            focus_applied=True,
        )
    )

    events = terminal_sequence(
        acc,
        {'input_tokens': 48_000, 'output_tokens': 1_200, 'total_tokens': 49_200},
        provider='openai',
        model_name='gpt-5',
    )
    terminal = [e for e in events if e.kind == EventKind.RUN_TERMINAL][-1]
    assert terminal.payload['usage']['input_tokens'] == 48_000
    assert terminal.payload['context'] == {
        'input_tokens': 16_000,
        'context_window': 128_000,
        'cache_read_tokens': 4_000,
        'provider': 'openai',
        'model': 'gpt-5',
        'compaction': {
            'status': 'compacted',
            'messages_compacted': 6,
            'focus_applied': True,
        },
    }


@pytest.mark.asyncio
async def test_executor_strips_compact_header_wires_configurable_and_skips_on_resume() -> None:
    """Executor снимает `/compact [focus]` на обычном ходе, прокидывает `context_window` и не трогает resume."""
    recorded_calls: list[dict[str, Any]] = []

    class _FakeHandle:
        name = 'assistant'
        provider = 'openai'
        model_name = 'gpt-5'
        context_window = 200_000
        recursion_limit = 25
        max_total_tokens = None
        max_wall_clock_sec = None
        max_cost_usd = None
        interrupt_on = ()

        def __init__(self) -> None:
            self.base_metadata: dict[str, Any] = {}
            self.base_tags: list[str] = []

        def astream(self, graph_input: Any, **kwargs: Any) -> AsyncIterator[Any]:
            recorded_calls.append({'input': graph_input, 'kwargs': kwargs})

            async def _gen() -> AsyncIterator[Any]:
                ai = AIMessage(
                    content='Ответ модели',
                    id='ai-exec-1',
                    usage_metadata={
                        'input_tokens': 9_000,
                        'output_tokens': 100,
                        'total_tokens': 9_100,
                        'input_token_details': {'cache_read': 0},
                    },
                )
                yield ('messages', (ai, {}))
                yield ('values', {'messages': [HumanMessage(content='тело', id='h-1'), ai]})

            return _gen()

        @property
        def graph(self) -> Any:
            return SimpleNamespace(astream=self._graph_astream)

        def _graph_astream(self, command: Any, **kwargs: Any) -> AsyncIterator[Any]:
            recorded_calls.append({'resume_command': command, 'kwargs': kwargs})

            async def _gen() -> AsyncIterator[Any]:
                ai = AIMessage(
                    content='Ответ после HITL',
                    id='ai-resume-1',
                    usage_metadata={'input_tokens': 7_500, 'output_tokens': 80, 'total_tokens': 7_580},
                )
                yield ('messages', (ai, {}))

            return _gen()

    handle = _FakeHandle()

    async def _resolve(_agent_id: str) -> Any:
        return handle

    executor = RegistryRunExecutor(registry=cast('Any', SimpleNamespace()), handle_resolver=_resolve)

    # 1. Обычный новый ход с `/compact фокус\nПроверь память`: заголовок снят, configurable заполнен.
    req = RunRequest(
        run_id='run-compact-1',
        conversation_id='conv-1',
        user_id='user-a',
        agent_id='assistant',
        thread_id='thread-1',
        prompt='/compact сохрани план релиза\nПроверь мою память',
    )
    events = [event async for event in executor.stream(req)]
    call = recorded_calls[0]
    sent_text = str(call['input']['messages'][0].content)
    assert '/compact' not in sent_text
    assert 'сохрани план релиза' not in sent_text
    assert 'Проверь мою память' in sent_text
    cfg = call['kwargs']['config']['configurable']
    assert cfg[MANUAL_COMPACTION_CONFIG_KEY] == {
        'request_id': 'run-compact-1',
        'focus': 'сохрани план релиза',
    }
    term = [e for e in events if e.kind == EventKind.RUN_TERMINAL][-1]
    assert term.payload['status'] == RunStatus.COMPLETED.value
    assert term.payload['context']['input_tokens'] == 9_000
    assert term.payload['context']['context_window'] == 200_000
    assert term.payload['context']['cache_read_tokens'] == 0

    # 2. `resume_from_checkpoint=True` НЕ разбирает `/compact` повторно.
    req_ckpt = RunRequest(
        run_id='run-compact-2',
        conversation_id='conv-1',
        user_id='user-a',
        agent_id='assistant',
        thread_id='thread-1',
        prompt='/compact повтор\nТекст',
        resume_from_checkpoint=True,
    )
    _ = [event async for event in executor.stream(req_ckpt)]
    ckpt_call = recorded_calls[1]
    assert ckpt_call['input'] is None
    assert MANUAL_COMPACTION_CONFIG_KEY not in ckpt_call['kwargs']['config']['configurable']

    # 3. HITL `resume()` НЕ разбирает `/compact`, но передаёт `context_window` и отдаёт `context`.
    res_req = ResumeRequest(
        run_id='run-compact-3',
        conversation_id='conv-1',
        user_id='user-a',
        agent_id='assistant',
        thread_id='thread-1',
        decisions=({'type': 'approve'},),
    )
    res_events = [event async for event in executor.resume(res_req)]
    res_call = recorded_calls[2]
    assert MANUAL_COMPACTION_CONFIG_KEY not in res_call['kwargs']['config']['configurable']
    res_term = [e for e in res_events if e.kind == EventKind.RUN_TERMINAL][-1]
    assert res_term.payload['context']['input_tokens'] == 7_500
    assert res_term.payload['context']['context_window'] == 200_000


def test_summary_usage_scope_counts_toward_cost_budget_without_polluting_latest_context() -> None:
    """Токены суммаризации попадают в `usage`/`root_tokens`/бюджет, но не трогают `latest_root_context`."""
    budget_hit: list[str] = []
    ledger = UsageLedger(max_total_tokens=10_000, on_budget_exceeded=budget_hit.append)
    root_msg = AIMessage(
        content='root reply',
        id='ai-root-1',
        usage_metadata={'input_tokens': 4_000, 'output_tokens': 200, 'total_tokens': 4_200},
    )
    ledger.record_message(root_msg, provider='openai', model='gpt-5', scope='root')
    assert ledger.latest_root_context is not None
    assert ledger.latest_root_context.input_tokens == 4_000

    with summary_usage_scope(ledger, provider='openai', model_name='gpt-5'):
        summary_reply = AIMessage(
            content='summary body',
            id='ai-sum-1',
            usage_metadata={'input_tokens': 7_000, 'output_tokens': 500, 'total_tokens': 7_500},
        )
        record_summary_model_usage(summary_reply, model_hint='gpt-5')

    # Суммаризация учтена в общих и root-токенах и сработал токен-бюджет.
    assert ledger.input_tokens == 11_000
    assert ledger.output_tokens == 700
    assert ledger.root_input_tokens == 11_000
    assert ledger.root_output_tokens == 700
    assert budget_hit == ['token_budget']
    # Но оценка текущего окна корневой модели осталась от реального корневого вызова.
    assert ledger.latest_root_context is not None
    assert ledger.latest_root_context.input_tokens == 4_000


@pytest.mark.asyncio
async def test_executor_attaches_context_and_enforces_max_cost_usd_with_summary_call() -> None:
    """`awaiting_decision` сохраняет `context`, а `max_cost_usd` учитывает вызов суммаризатора."""

    class _InterruptHandle:
        name = 'assistant'
        provider = 'openai'
        model_name = 'gpt-5'
        context_window = 128_000
        recursion_limit = 25
        max_total_tokens = None
        max_wall_clock_sec = None
        max_cost_usd = 0.01
        interrupt_on = ()

        def __init__(self) -> None:
            self.base_metadata: dict[str, Any] = {}
            self.base_tags: list[str] = []

        def astream(self, _graph_input: Any, **_kwargs: Any) -> AsyncIterator[Any]:
            async def _gen() -> AsyncIterator[Any]:
                # Служебный вызов суммаризатора: 8000 input + 500 output -> превышает $0.01 при $2/1M.
                record_summary_model_usage(
                    AIMessage(
                        content='summary',
                        id='sum-cost-1',
                        usage_metadata={'input_tokens': 8_000, 'output_tokens': 500, 'total_tokens': 8_500},
                    ),
                    model_hint='gpt-5',
                )
                ai = AIMessage(
                    content='part',
                    id='ai-cost-1',
                    usage_metadata={'input_tokens': 2_000, 'output_tokens': 100, 'total_tokens': 2_100},
                )
                yield ('messages', (ai, {}))

            return _gen()

    handle = _InterruptHandle()

    async def _resolve(_agent_id: str) -> Any:
        return handle

    price = SimpleNamespace(input_per_1m=2.0, output_per_1m=4.0)
    executor = RegistryRunExecutor(
        registry=cast('Any', SimpleNamespace()),
        handle_resolver=_resolve,
        pricing=lambda _p, _m: cast('Any', price),
    )
    req = RunRequest(
        run_id='run-cost-sum',
        conversation_id='conv-1',
        user_id='user-a',
        agent_id='assistant',
        thread_id='thread-1',
        prompt='Проверь память',
    )
    events = [event async for event in executor.stream(req)]
    term = [e for e in events if e.kind == EventKind.RUN_TERMINAL][-1]
    assert term.payload['status'] == RunStatus.DEGRADED.value
    assert term.payload['degraded_reason'] == 'cost_budget'
    assert term.payload['usage']['total_tokens'] == 10_600
    # `context` показывает только последний корневой вызов (2000), а не сумму (10000).
    assert term.payload['context']['input_tokens'] == 2_000
    assert term.payload['context']['context_window'] == 128_000
