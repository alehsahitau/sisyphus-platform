"""Producer citations памяти в executor и запись `metadata.citations` worker'ом."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.agent_core.prompts import compose_runtime_user_prompt
from src.agent_core.registry import AgentRegistry
from src.application.citations import Citation, CitationCandidate
from src.application.conversations.history import ConversationHistoryService
from src.application.errors import FinalReplyWriteError
from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.runs import worker_finalize
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.worker import RunWorker
from src.application.shared.dto import RunRequest
from src.application.shared.ports import ResumeRequest
from src.infrastructure.agent_runtime import RegistryRunExecutor
from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunRepository,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    import pytest

    from src.application.citations import CitationVerifierPort
    from src.application.runs.dto import RunEventRecord, RunMetrics, RunRecord


class _Verifier:
    """Фейковая owner-scoped проверка кандидатов с управляемым ответом."""

    def __init__(
        self,
        *,
        statuses: dict[tuple[str, str], str | None] | None = None,
        default: str | None = 'confirmed',
        error: Exception | None = None,
    ) -> None:
        self.statuses = statuses or {}
        self.default = default
        self.error = error
        self.calls: list[tuple[str, CitationCandidate]] = []

    async def verify(self, *, user_id: str, candidate: CitationCandidate) -> Citation | None:
        self.calls.append((user_id, candidate))
        if self.error is not None:
            raise self.error
        status = self.statuses.get((candidate.kind, candidate.ref), self.default)
        if status is None:
            return None
        return Citation(kind=candidate.kind, ref=candidate.ref, status=status)


class _WrongContractVerifier:
    """Проверка, возвращающая чужой ref/статус: исполнитель обязан отбросить."""

    async def verify(self, *, user_id: str, candidate: CitationCandidate) -> Citation | None:
        del user_id, candidate
        return Citation(kind='memory', ref='memory:other.md@rev9', status='certain')


class _Handle:
    """Граф-заглушка: отдаёт заранее заданные чанки стрима."""

    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks
        self.provider = 'ollama'
        self.model_name = 'qwen3:8b'
        self.recursion_limit = 25
        self.max_total_tokens: int | None = None
        self.max_wall_clock_sec: float | None = None
        self.max_cost_usd: float | None = None
        self.interrupt_on: dict[str, bool] = {}

    async def astream(self, prompt: Any, **kwargs: Any) -> AsyncIterator[Any]:
        del prompt, kwargs
        for chunk in self._chunks:
            yield chunk


class _ResumeGraph:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks

    async def astream(self, command: Any, **kwargs: Any) -> AsyncIterator[Any]:
        del command, kwargs
        for chunk in self._chunks:
            yield chunk


class _ResumeHandle(_Handle):
    def __init__(self, chunks: list[Any]) -> None:
        super().__init__(chunks)
        self.graph = _ResumeGraph(chunks)
        self.name = 'assistant'
        self.base_metadata: dict[str, Any] = {}
        self.base_tags: tuple[str, ...] = ()


class _StaticExecutor:
    """Исполнитель для worker-теста: отдаёт готовые события."""

    def __init__(self, events: list[RuntimeEvent]) -> None:
        self._events = events
        self.requests: list[RunRequest] = []

    async def stream(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        self.requests.append(request)
        for event in self._events:
            yield event


class _NeverResumer:
    """Resume-порт, который не вызывается в сценарии нового хода."""

    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        if False:  # pragma: no cover - пустой async-генератор
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _FailingAtomicFinalizer(InMemoryRunFinalizer):
    """Атомарный финализатор, падающий на записи final_reply для проверки fallback."""

    supports_atomic_final_reply = True

    async def finalize(  # noqa: PLR0913 - повторяет сигнатуру порта для проверки fallback
        self,
        *,
        run_id: str,
        worker_id: str | None,
        status: RunStatus,
        event: RunEventRecord,
        now: datetime,
        error_code: str | None = None,
        error_message: str | None = None,
        metrics: RunMetrics | None = None,
        resume_payload: dict[str, object] | None = None,
        attempt: int | None = None,
        final_reply: object | None = None,
        trace_id: str | None = None,
        trace_parent: str | None = None,
    ) -> RunRecord | None:
        if final_reply is not None:
            raise FinalReplyWriteError('история недоступна в транзакции финала')
        return await super().finalize(
            run_id=run_id,
            worker_id=worker_id,
            status=status,
            event=event,
            now=now,
            error_code=error_code,
            error_message=error_message,
            metrics=metrics,
            resume_payload=resume_payload,
            attempt=attempt,
            final_reply=None,
            trace_id=trace_id,
            trace_parent=trace_parent,
        )


def _request(*, run_id: str = 'run-cit', prompt: str = 'Проверь память') -> RunRequest:
    return RunRequest(
        agent_id='assistant',
        prompt=prompt,
        user_id='u-a',
        conversation_id='conv-cit',
        thread_id='thread-cit',
        run_id=run_id,
    )


def _envelope(data: object, *, status: str = 'ok', error_code: str | None = None) -> str:
    return json.dumps({'status': status, 'error_code': error_code, 'data': data}, ensure_ascii=False)


def _executor(chunks: list[Any], *, verifier: CitationVerifierPort | None) -> RegistryRunExecutor:
    async def _resolve(_name: str) -> Any:
        return _Handle(chunks)

    return RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_resolve, citation_verifier=verifier)


def _resume_executor(chunks: list[Any], *, verifier: CitationVerifierPort | None) -> RegistryRunExecutor:
    handle = _ResumeHandle(chunks)

    async def _resolve(_name: str) -> Any:
        return handle

    return RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_resolve, citation_verifier=verifier)


async def _collect(executor: RegistryRunExecutor) -> list[RuntimeEvent]:
    return [event async for event in executor.stream(_request())]


class _ThreadHandle:
    """Handle одного thread_id: отдаёт заранее заданные чанки по ходам."""

    def __init__(self, turns: list[list[Any]]) -> None:
        self._turns = turns
        self._turn = 0
        self.provider = 'ollama'
        self.model_name = 'qwen3:8b'
        self.recursion_limit = 25
        self.max_total_tokens: int | None = None
        self.max_wall_clock_sec: float | None = None
        self.max_cost_usd: float | None = None
        self.interrupt_on: dict[str, bool] = {}

    async def astream(self, prompt: Any, **kwargs: Any) -> AsyncIterator[Any]:
        del prompt, kwargs
        chunks = self._turns[self._turn]
        self._turn += 1
        for chunk in chunks:
            yield chunk


def _thread_executor(turns: list[list[Any]], *, verifier: CitationVerifierPort | None) -> RegistryRunExecutor:
    handle = _ThreadHandle(turns)

    async def _resolve(_name: str) -> Any:
        return handle

    return RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_resolve, citation_verifier=verifier)


def _tool_chunk(name: str, envelope: str, *, call_id: str = 'call-1') -> tuple[str, dict[str, Any]]:
    return (
        'values',
        {
            'messages': [
                AIMessage(content='', tool_calls=[{'id': call_id, 'name': name, 'args': {}}]),
                ToolMessage(content=envelope, tool_call_id=call_id, name=name),
            ]
        },
    )


def _final_chunk(text: str = 'Готово') -> tuple[str, dict[str, Any]]:
    return ('values', {'messages': [AIMessage(content=text)]})


def _memory_envelope(*items: Mapping[str, object]) -> str:
    return _envelope({'items': list(items)})


async def test_second_turn_does_not_inherit_previous_turn_citations_or_tool_events() -> None:
    """Второй ход в том же thread не получает citations и tool-события первого."""
    verifier = _Verifier()
    prompt1 = compose_runtime_user_prompt('Первый вопрос')
    prompt2 = compose_runtime_user_prompt('Второй вопрос')
    first_turn = [
        (
            'values',
            {
                'messages': [
                    HumanMessage(content=prompt1),
                    AIMessage(
                        content='',
                        tool_calls=[{'id': 'old-call', 'name': 'search_memory', 'args': {'query': 'город'}}],
                    ),
                    ToolMessage(
                        content=_memory_envelope({'path': 'MEMORY.md', 'revision': 3}),
                        tool_call_id='old-call',
                        name='search_memory',
                    ),
                    AIMessage(content='Первый ответ'),
                ]
            },
        )
    ]
    second_turn = [
        (
            'values',
            {
                'messages': [
                    HumanMessage(content=prompt1),
                    AIMessage(
                        content='',
                        tool_calls=[{'id': 'old-call', 'name': 'search_memory', 'args': {'query': 'город'}}],
                    ),
                    ToolMessage(
                        content=_memory_envelope({'path': 'MEMORY.md', 'revision': 3}),
                        tool_call_id='old-call',
                        name='search_memory',
                    ),
                    AIMessage(content='Первый ответ'),
                    HumanMessage(content=prompt2),
                    AIMessage(content='Второй ответ без инструментов'),
                ]
            },
        )
    ]
    executor = _thread_executor([first_turn, second_turn], verifier=verifier)

    first_events = [event async for event in executor.stream(_request(run_id='run-cit-1'))]
    second_events = [event async for event in executor.stream(_request(run_id='run-cit-2', prompt='Второй вопрос'))]

    first_final = next(event for event in first_events if event.kind is EventKind.MESSAGE_FINAL)
    assert first_final.payload['citations'] == [
        {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'}
    ]
    second_final = next(event for event in second_events if event.kind is EventKind.MESSAGE_FINAL)
    assert second_final.payload == {'text': 'Второй ответ без инструментов'}
    assert [
        event
        for event in second_events
        if event.kind in {EventKind.TOOL_START, EventKind.TOOL_RESULT, EventKind.TOOL_DETAIL}
    ] == []
    assert len(verifier.calls) == 1


async def test_second_turn_citations_include_current_tool_results_only() -> None:
    """Текущие tool results второго хода дают citations без старых."""
    verifier = _Verifier()
    prompt1 = compose_runtime_user_prompt('Первый вопрос')
    prompt2 = compose_runtime_user_prompt('Второй вопрос')
    history = [
        HumanMessage(content=prompt1),
        AIMessage(content='', tool_calls=[{'id': 'old-call', 'name': 'search_memory', 'args': {}}]),
        ToolMessage(
            content=_memory_envelope({'path': 'notes/old.md', 'revision': 1}),
            tool_call_id='old-call',
            name='search_memory',
        ),
        AIMessage(content='Первый ответ'),
    ]
    current = [
        HumanMessage(content=prompt2),
        AIMessage(
            content='',
            tool_calls=[
                {'id': 'cur-1', 'name': 'search_memory', 'args': {'query': 'предпочтения'}},
                {'id': 'cur-2', 'name': 'search_memory', 'args': {'query': 'память'}},
            ],
        ),
        ToolMessage(
            content=_memory_envelope({'path': 'notes/prefs.md', 'revision': 3}),
            tool_call_id='cur-1',
            name='search_memory',
        ),
        ToolMessage(
            content=_envelope({'items': [{'locator': 'memory:MEMORY.md@rev3'}]}),
            tool_call_id='cur-2',
            name='search_memory',
        ),
        AIMessage(content='Второй ответ'),
    ]
    first_turn = [('values', {'messages': history})]
    second_turn = [('values', {'messages': [*history, *current]})]
    executor = _thread_executor([first_turn, second_turn], verifier=verifier)

    first_events = [event async for event in executor.stream(_request(run_id='run-cit-1'))]
    second_events = [event async for event in executor.stream(_request(run_id='run-cit-2', prompt='Второй вопрос'))]

    first_final = next(event for event in first_events if event.kind is EventKind.MESSAGE_FINAL)
    assert first_final.payload['citations'] == [
        {'kind': 'memory', 'ref': 'memory:notes/old.md@rev1', 'status': 'confirmed'}
    ]
    second_final = next(event for event in second_events if event.kind is EventKind.MESSAGE_FINAL)
    assert second_final.payload['citations'] == [
        {'kind': 'memory', 'ref': 'memory:notes/prefs.md@rev3', 'status': 'confirmed'},
        {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'},
    ]
    second_tools = [event for event in second_events if event.kind in {EventKind.TOOL_START, EventKind.TOOL_RESULT}]
    assert [event.payload.get('call_id') for event in second_tools] == ['cur-1', 'cur-2', 'cur-1', 'cur-2']
    assert verifier.calls[1:] == [
        ('u-a', CitationCandidate(kind='memory', ref='memory:notes/prefs.md@rev3')),
        ('u-a', CitationCandidate(kind='memory', ref='memory:MEMORY.md@rev3')),
    ]


async def test_checkpoint_resume_with_injected_messages_keeps_current_citations() -> None:
    """Steer/checkpoint-resume: текущие вызовы дают citations без дублей."""
    verifier = _Verifier()
    chunks = [
        (
            'values',
            {
                'messages': [
                    AIMessage(content='Прошлый ответ'),
                    HumanMessage(content='Текущий запрос'),
                    AIMessage(content='', tool_calls=[{'id': 'cur-1', 'name': 'search_memory', 'args': {}}]),
                    ToolMessage(
                        content=_memory_envelope({'path': 'notes/current.md', 'revision': 2}),
                        tool_call_id='cur-1',
                        name='search_memory',
                    ),
                    HumanMessage(content='Очередь: уточни'),
                    AIMessage(content='', tool_calls=[{'id': 'cur-2', 'name': 'search_memory', 'args': {}}]),
                    ToolMessage(
                        content=_envelope({'items': [{'path': 'MEMORY.md', 'revision': 3}]}),
                        tool_call_id='cur-2',
                        name='search_memory',
                    ),
                    AIMessage(content='Финал после очереди'),
                ]
            },
        )
    ]
    executor = _executor(chunks, verifier=verifier)
    resume_request = replace(_request(run_id='run-resume-steer', prompt=''), resume_from_checkpoint=True)
    events = [event async for event in executor.stream(resume_request)]

    final = next(event for event in events if event.kind is EventKind.MESSAGE_FINAL)
    assert final.payload['citations'] == [
        {'kind': 'memory', 'ref': 'memory:notes/current.md@rev2', 'status': 'confirmed'},
        {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'},
    ]
    assert len(verifier.calls) == 2


async def test_executor_emits_citations_only_in_message_final_without_text() -> None:
    """Успешный allowlist-результат даёт citations в `message.final` без PII и текста."""
    sentinel = 'SENTINEL-PII-TEXT'
    verifier = _Verifier()
    chunks = [
        (
            'values',
            {
                'messages': [
                    AIMessage(
                        content='',
                        tool_calls=[
                            {'id': 'call-1', 'name': 'search_memory', 'args': {'query': 'память'}},
                        ],
                    ),
                    ToolMessage(
                        content=_memory_envelope(
                            {
                                'path': 'MEMORY.md',
                                'revision': 3,
                                'excerpt': sentinel,
                                'locator': 'memory:MEMORY.md@rev3',
                            },
                            {
                                'path': 'notes/prefs.md',
                                'revision': 3,
                                'excerpt': sentinel,
                                'locator': 'memory:notes/prefs.md@rev3',
                            },
                        ),
                        tool_call_id='call-1',
                        name='search_memory',
                    ),
                ]
            },
        ),
        _final_chunk('Ответ по памяти'),
    ]

    events = await _collect(_executor(chunks, verifier=verifier))

    kinds = [event.kind for event in events]
    assert EventKind.TOOL_RESULT in kinds
    final = next(event for event in events if event.kind is EventKind.MESSAGE_FINAL)
    assert kinds.index(EventKind.TOOL_RESULT) < kinds.index(EventKind.MESSAGE_FINAL)
    assert final.payload == {
        'text': 'Ответ по памяти',
        'citations': [
            {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'},
            {'kind': 'memory', 'ref': 'memory:notes/prefs.md@rev3', 'status': 'confirmed'},
        ],
    }
    assert sentinel not in json.dumps(final.payload, ensure_ascii=False)
    assert all(set(item) == {'kind', 'ref', 'status'} for item in final.payload['citations'])
    assert verifier.calls[0][0] == 'u-a'
    assert {candidate for _, candidate in verifier.calls} == {
        CitationCandidate(kind='memory', ref='memory:MEMORY.md@rev3'),
        CitationCandidate(kind='memory', ref='memory:notes/prefs.md@rev3'),
    }
    assert events[-1].kind is EventKind.RUN_TERMINAL
    assert events[-1].payload['status'] == RunStatus.COMPLETED.value


async def test_executor_does_not_trust_model_text_args_errors_or_non_allowlisted() -> None:
    """Текст модели, args, ошибки, pending и чужие инструменты citations не дают."""
    verifier = _Verifier()
    chunks = [
        (
            'values',
            {
                'messages': [
                    AIMessage(
                        content='Учитывай memory:MEMORY.md@rev3',
                        tool_calls=[{'id': 'call-1', 'name': 'search_memory', 'args': {'query': 'MEMORY.md@rev3'}}],
                    ),
                    ToolMessage(
                        content=_envelope(None, status='error', error_code='approval_pending'),
                        tool_call_id='call-1',
                        name='search_memory',
                    ),
                    AIMessage(content='', tool_calls=[{'id': 'call-2', 'name': 'search_memory', 'args': {}}]),
                    ToolMessage(
                        content=_envelope({'items': [{'path': '../forged.md', 'revision': 1}]}),
                        tool_call_id='call-2',
                        name='search_memory',
                    ),
                    AIMessage(content='', tool_calls=[{'id': 'call-3', 'name': 'web_search', 'args': {}}]),
                    ToolMessage(
                        content=_memory_envelope({'path': 'MEMORY.md', 'revision': 3}),
                        tool_call_id='call-3',
                        name='web_search',
                    ),
                ]
            },
        ),
        _final_chunk('Обычный ответ без ссылок'),
    ]

    events = await _collect(_executor(chunks, verifier=verifier))

    final = next(event for event in events if event.kind is EventKind.MESSAGE_FINAL)
    assert final.payload == {'text': 'Обычный ответ без ссылок'}
    assert verifier.calls == []


async def test_executor_drops_foreign_stale_failed_and_wrong_contract_verifier() -> None:
    """Отказ, сбой, отсутствие порта и чужой контракт проверки не дают citations."""
    chunks = [
        _tool_chunk(
            'search_memory',
            _memory_envelope({'path': 'MEMORY.md', 'revision': 3}),
        ),
        _final_chunk('Ответ'),
    ]
    for verifier in (
        _Verifier(default=None),
        _Verifier(error=RuntimeError('db down')),
        _WrongContractVerifier(),
        None,
    ):
        events = await _collect(_executor(chunks, verifier=verifier))
        final = next(event for event in events if event.kind is EventKind.MESSAGE_FINAL)
        assert final.payload == {'text': 'Ответ'}
        assert events[-1].kind is EventKind.RUN_TERMINAL
        assert events[-1].payload['status'] == RunStatus.COMPLETED.value


async def test_executor_logs_verifier_unavailable_without_ref_or_pii(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Без резолвера WARNING не содержит ref, текста, владельца и payload."""
    sentinel = 'SENTINEL-PAYLOAD-TEXT'
    chunks = [
        _tool_chunk(
            'search_memory',
            _memory_envelope({'path': 'MEMORY.md', 'revision': 3, 'excerpt': sentinel}),
        ),
        _final_chunk('Ответ'),
    ]
    with caplog.at_level(logging.WARNING, logger='sisyphus.infrastructure.agent_runtime.citation_payloads'):
        events = await _collect(_executor(chunks, verifier=None))

    final = next(event for event in events if event.kind is EventKind.MESSAGE_FINAL)
    assert final.payload == {'text': 'Ответ'}
    records = [
        record
        for record in caplog.records
        if record.name == 'sisyphus.infrastructure.agent_runtime.citation_payloads'
        and record.levelno == logging.WARNING
    ]
    assert len(records) == 1
    record = records[0]
    assert getattr(record, 'reason', '') == 'verifier_unavailable'
    assert getattr(record, 'count', None) == 1
    rendered = json.dumps(record.__dict__, default=str, ensure_ascii=False) + record.getMessage()
    for leaked in ('memory:MEMORY.md@rev3', sentinel, 'u-a', 'run-cit'):
        assert leaked not in rendered


async def test_executor_deduplicates_repeated_refs_and_limits_to_eight() -> None:
    """Повтор одного ref не дублируется, список citations ограничен восемью."""
    verifier = _Verifier()
    items = [
        {'path': 'MEMORY.md', 'revision': 3},
        {'path': 'MEMORY.md', 'revision': 3},
        *[{'path': f'notes/{index}.md', 'revision': 3} for index in range(10)],
    ]
    chunks = [
        _tool_chunk('search_memory', _memory_envelope(*items), call_id='call-1'),
        _final_chunk('Ответ'),
    ]

    events = await _collect(_executor(chunks, verifier=verifier))

    final = next(event for event in events if event.kind is EventKind.MESSAGE_FINAL)
    citations = final.payload['citations']
    assert len(citations) == 8
    keys = [(item['kind'], item['ref']) for item in citations]
    assert len(set(keys)) == 8
    assert citations[0] == {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'}


async def test_executor_does_not_emit_citations_for_paused_or_empty_answer() -> None:
    """HITL-пауза и пустой финал не содержат `message.final`, а значит и citations."""
    verifier = _Verifier()
    paused_chunks = [
        _tool_chunk(
            'search_memory',
            _memory_envelope({'path': 'MEMORY.md', 'revision': 3}),
        ),
        ('updates', {'__interrupt__': ({'value': 'Approve'},)}),
    ]
    paused_events = await _collect(_executor(paused_chunks, verifier=verifier))
    assert not [event for event in paused_events if event.kind is EventKind.MESSAGE_FINAL]
    assert paused_events[-1].payload['status'] == RunStatus.AWAITING_DECISION.value
    assert verifier.calls == []

    empty_chunks = [
        _tool_chunk(
            'search_memory',
            _memory_envelope({'path': 'MEMORY.md', 'revision': 3}),
        ),
        ('values', {'messages': [AIMessage(content='')]}),
    ]
    empty_events = await _collect(_executor(empty_chunks, verifier=verifier))
    assert not [event for event in empty_events if event.kind is EventKind.MESSAGE_FINAL]
    assert verifier.calls == []


async def test_resume_keeps_current_run_citations_without_previous_turn_leak() -> None:
    """HITL resume сохраняет доказательства текущего запуска и не берёт прошлый ход."""
    verifier = _Verifier()
    history = [
        AIMessage(content='', tool_calls=[{'id': 'prev-call', 'name': 'search_memory', 'args': {}}]),
        ToolMessage(
            content=_memory_envelope({'path': 'notes/prev.md', 'revision': 1}),
            tool_call_id='prev-call',
            name='search_memory',
        ),
        AIMessage(content='Прошлый ответ'),
        HumanMessage(content='Текущий запрос'),
        AIMessage(content='', tool_calls=[{'id': 'cur-call', 'name': 'search_memory', 'args': {}}]),
        ToolMessage(
            content=_memory_envelope({'path': 'notes/current.md', 'revision': 2}),
            tool_call_id='cur-call',
            name='search_memory',
        ),
        AIMessage(content='', tool_calls=[{'id': 'hitl-call', 'name': 'propose_memory_note', 'args': {}}]),
    ]
    chunks = [
        ('values', {'messages': history}),
        ('values', {'messages': [*history, AIMessage(content='Продолжаю после паузы')]}),
    ]
    request = ResumeRequest(
        run_id='run-resume',
        agent_id='assistant',
        user_id='u-a',
        thread_id='conv-cit',
        conversation_id='conv-cit',
        decisions=({'type': 'approve'},),
    )

    events = [event async for event in _resume_executor(chunks, verifier=verifier).resume(request)]

    final = next(event for event in events if event.kind is EventKind.MESSAGE_FINAL)
    assert final.payload['citations'] == [
        {'kind': 'memory', 'ref': 'memory:notes/current.md@rev2', 'status': 'confirmed'}
    ]
    assert verifier.calls == [('u-a', CitationCandidate(kind='memory', ref='memory:notes/current.md@rev2'))]


async def test_resume_does_not_duplicate_citations_when_tool_result_repeats() -> None:
    """Повторный снимок checkpoint не дублирует refs и не зовёт проверку дважды."""
    verifier = _Verifier()
    history = [
        HumanMessage(content='Текущий запрос'),
        AIMessage(content='', tool_calls=[{'id': 'cur-call', 'name': 'search_memory', 'args': {}}]),
        ToolMessage(
            content=_memory_envelope({'path': 'MEMORY.md', 'revision': 3}),
            tool_call_id='cur-call',
            name='search_memory',
        ),
        AIMessage(content='', tool_calls=[{'id': 'hitl-call', 'name': 'propose_memory_note', 'args': {}}]),
    ]
    chunks = [
        ('values', {'messages': history}),
        ('values', {'messages': [*history, AIMessage(content='Готово')]}),
    ]
    request = ResumeRequest(
        run_id='run-resume-2',
        agent_id='assistant',
        user_id='u-a',
        thread_id='conv-cit',
        conversation_id='conv-cit',
        decisions=({'type': 'approve'},),
    )

    events = [event async for event in _resume_executor(chunks, verifier=verifier).resume(request)]

    final = next(event for event in events if event.kind is EventKind.MESSAGE_FINAL)
    assert final.payload['citations'] == [{'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'}]
    assert len(verifier.calls) == 1


async def _worker_context() -> tuple[RunWorker, RunCoordinator, InMemoryConversationRepository, InMemoryRunEventStore]:
    now = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    coordinator = RunCoordinator(
        runs=runs,
        events=cast('Any', events),
        clock=lambda: now,
        finalizer=InMemoryRunFinalizer(runs=runs, events=events),
    )
    conversations = InMemoryConversationRepository()
    history = ConversationHistoryService(conversations=conversations, clock=lambda: now)
    worker = RunWorker(
        runs=coordinator,
        executor=_StaticExecutor([]),
        resumer=_NeverResumer(),
        worker_id='worker-current',
        history=history,
    )
    return worker, coordinator, conversations, events


async def test_worker_fallback_preserves_citations_in_assistant_message_metadata() -> None:
    """Fallback после сбоя атомарной истории сохраняет citations в metadata ответа."""
    now = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    finalizer = _FailingAtomicFinalizer(runs=runs, events=events)
    coordinator = RunCoordinator(runs=runs, events=cast('Any', events), clock=lambda: now, finalizer=finalizer)
    conversations = InMemoryConversationRepository()
    history = ConversationHistoryService(conversations=conversations, clock=lambda: now)
    record = await coordinator.accept(
        conversation_id='conv-fallback',
        thread_id='conv-fallback',
        user_id='u-a',
        agent_id='assistant',
        prompt='Проверь память',
    )
    citations = [{'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'}]
    executor = _StaticExecutor(
        [
            RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'Ответ после сбоя', 'citations': citations}),
            RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}),
        ]
    )
    worker = RunWorker(
        runs=coordinator,
        executor=executor,
        resumer=_NeverResumer(),
        worker_id='worker-fallback',
        history=history,
    )

    assert await worker.tick() == 1

    stored = await conversations.list_messages('conv-fallback', limit=10)
    assistant = next(item for item in stored if item.role == 'assistant')
    assert assistant.metadata == {'citations': citations}
    finished = await runs.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.DEGRADED
    terminal = await events.find_last(run_id=record.run_id, kind=EventKind.RUN_TERMINAL)
    assert terminal is not None
    assert terminal.payload['degraded_reason'] == 'history_write_failed'


async def test_worker_writes_verified_citations_to_assistant_message_metadata() -> None:
    """Worker переносит citations из `message.final` в metadata ответа."""
    worker, coordinator, conversations, events = await _worker_context()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='u-a',
        agent_id='assistant',
        prompt='Проверь память',
    )
    citations = [{'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'}]
    worker._executor = _StaticExecutor(
        [
            RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'Ответ готов', 'citations': citations}),
            RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}),
        ]
    )

    assert await worker.tick() == 1

    journal = await events.list_after(run_id=record.run_id)
    final_event = next(item for item in journal if item.kind is EventKind.MESSAGE_FINAL)
    assert final_event.payload['citations'] == citations
    stored = await conversations.list_messages('conv-1', limit=10)
    assistant = next(item for item in stored if item.role == 'assistant')
    assert assistant.metadata == {'citations': citations}
    assert assistant.citations == (Citation(kind='memory', ref='memory:MEMORY.md@rev3', status='confirmed'),)


async def test_worker_parse_error_in_citations_keeps_final_reply_without_partial_metadata(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой разбора citations не теряет финальный ответ и не оставляет частичную metadata."""
    worker, coordinator, conversations, _events = await _worker_context()
    await coordinator.accept(
        conversation_id='conv-broken-cit',
        thread_id='conv-broken-cit',
        user_id='u-a',
        agent_id='assistant',
        prompt='Проверь память',
    )
    sentinel = 'SENTINEL-CITATIONS-PARSE'
    worker._executor = _StaticExecutor(
        [
            RuntimeEvent(
                EventKind.MESSAGE_FINAL,
                {
                    'text': 'Ответ сохранён',
                    'citations': [{'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'}],
                },
            ),
            RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}),
        ]
    )

    def _boom(payload: object) -> tuple[Citation, ...]:
        del payload
        raise RuntimeError(f'broken citations {sentinel}')

    monkeypatch.setattr(worker_finalize, 'citations_from_message_final', _boom)
    with caplog.at_level(logging.WARNING, logger='src.application.runs.worker_finalize'):
        assert await worker.tick() == 1

    stored = await conversations.list_messages('conv-broken-cit', limit=10)
    assistant = next(item for item in stored if item.role == 'assistant')
    assert assistant.content == 'Ответ сохранён'
    assert assistant.metadata.get('citations') is None
    assert assistant.citations == ()
    records = [
        item
        for item in caplog.records
        if item.name == 'src.application.runs.worker_finalize' and item.levelno == logging.WARNING
    ]
    assert records
    rendered = json.dumps(records[-1].__dict__, default=str, ensure_ascii=False) + records[-1].getMessage()
    assert sentinel not in rendered
    assert 'memory:MEMORY.md@rev3' not in rendered


async def test_worker_writes_citations_for_degraded_non_empty_answer() -> None:
    """Degraded с непустым ответом сохраняет citations в metadata, пустой — нет."""
    worker, coordinator, conversations, _events = await _worker_context()
    record = await coordinator.accept(
        conversation_id='conv-degraded-cit',
        thread_id='conv-degraded-cit',
        user_id='u-a',
        agent_id='assistant',
        prompt='Проверь память',
    )
    citations = [{'kind': 'memory', 'ref': 'memory:notes/prefs.md@rev3', 'status': 'confirmed'}]
    worker._executor = _StaticExecutor(
        [
            RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'Деградировавший ответ', 'citations': citations}),
            RuntimeEvent(
                EventKind.RUN_TERMINAL,
                {'status': RunStatus.DEGRADED.value, 'degraded_reason': 'token_budget'},
            ),
        ]
    )

    assert await worker.tick() == 1

    stored = await conversations.list_messages('conv-degraded-cit', limit=10)
    assistant = next(item for item in stored if item.role == 'assistant')
    assert assistant.metadata == {'citations': citations}
    finished = await coordinator.get(record.run_id)
    assert finished is not None
    assert finished.status is RunStatus.DEGRADED


async def test_worker_uses_last_message_final_of_current_stream() -> None:
    """Из двух message.final текущего потока metadata получает citations последнего."""
    worker, coordinator, conversations, _events = await _worker_context()
    await coordinator.accept(
        conversation_id='conv-last-final',
        thread_id='conv-last-final',
        user_id='u-a',
        agent_id='assistant',
        prompt='Проверь память',
    )
    first = [{'kind': 'memory', 'ref': 'memory:notes/first.md@rev1', 'status': 'confirmed'}]
    last = [{'kind': 'memory', 'ref': 'memory:notes/last.md@rev2', 'status': 'confirmed'}]
    worker._executor = _StaticExecutor(
        [
            RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'Первый черновик', 'citations': first}),
            RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'Финальный ответ', 'citations': last}),
            RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}),
        ]
    )

    assert await worker.tick() == 1

    stored = await conversations.list_messages('conv-last-final', limit=10)
    assistant = next(item for item in stored if item.role == 'assistant')
    assert assistant.content == 'Финальный ответ'
    assert assistant.metadata == {'citations': last}
