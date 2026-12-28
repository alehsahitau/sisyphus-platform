"""Seed контекста ветки в `RegistryRunExecutor` для первого хода разговора-ветки."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from langchain_core.messages import AIMessage, HumanMessage

from src.agent_core.registry import AgentRegistry
from src.application.events import EventKind, RunStatus
from src.application.shared.dto import RunRequest
from src.application.shared.ports import ResumeRequest
from src.infrastructure.agent_runtime import RegistryRunExecutor
from src.infrastructure.agent_runtime.projection import turn_marker_id

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import pytest

_REQUEST = RunRequest(
    agent_id='assistant',
    prompt='Новый вопрос',
    user_id='usr_1',
    conversation_id='conv-fork',
    thread_id='conv-fork',
    run_id='run-fork',
)


class _StateGraph:
    """Фейковый граф, отдающий заданный `StateSnapshot` или ошибку."""

    def __init__(self, *, state: Any = None, error: Exception | None = None) -> None:
        self._state = state
        self._error = error
        self.calls: list[Any] = []

    async def aget_state(self, config: Any) -> Any:
        self.calls.append(config)
        if self._error is not None:
            raise self._error
        return self._state


class _FakeHandle:
    """Handle с графом состояния и потоком завершённого ответа."""

    def __init__(self, *, state: Any = None, state_error: Exception | None = None) -> None:
        self.graph = _StateGraph(state=state, error=state_error)
        self.provider = 'ollama'
        self.model_name = 'qwen3:8b'
        self.recursion_limit = 25
        self.max_total_tokens: int | None = None
        self.max_wall_clock_sec: float | None = None
        self.max_cost_usd: float | None = None
        self.interrupt_on: dict[str, bool] = {}
        self.kwargs: dict[str, Any] = {}

    async def astream(self, prompt: Any, **kwargs: Any) -> AsyncIterator[Any]:
        self.kwargs = {'prompt': prompt, **kwargs}
        yield ('values', {'messages': [AIMessage(content='Готово')]})


class _FakeResumeGraph:
    def __init__(self) -> None:
        self.commands: list[Any] = []

    async def astream(self, command: Any, **_: Any) -> AsyncIterator[Any]:
        self.commands.append(command)
        yield ('values', {'messages': [AIMessage(content='Продолжаю после паузы')]})


class _FakeResumeHandle:
    def __init__(self) -> None:
        self.graph = _FakeResumeGraph()
        self.name = 'assistant'
        self.recursion_limit = 25
        self.base_metadata: dict[str, Any] = {}
        self.base_tags: tuple[str, ...] = ()
        self.provider = 'ollama'
        self.model_name = 'qwen3:8b'
        self.max_total_tokens: int | None = None
        self.max_wall_clock_sec: float | None = None
        self.max_cost_usd: float | None = None


def _executor(handle: Any, **kwargs: Any) -> RegistryRunExecutor:
    async def _resolve(_name: str) -> Any:
        return handle

    return RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_resolve, **kwargs)


async def _collect_stream(executor: RegistryRunExecutor, request: RunRequest = _REQUEST) -> list[Any]:
    return [event async for event in executor.stream(request)]


async def test_fork_context_seeds_empty_checkpoint_with_user_and_assistant_messages() -> None:
    """Пустой checkpoint получает контекст ветки и новый пользовательский ход."""
    # Arrange
    handle = _FakeHandle(state=SimpleNamespace(values={}))

    async def _fork_context(conversation_id: str, user_id: str) -> tuple[tuple[str, str], ...]:
        assert conversation_id == 'conv-fork'
        assert user_id == 'usr_1'
        return (('user', 'Первый вопрос'), ('assistant', 'Первый ответ'))

    # Act
    events = await _collect_stream(_executor(handle, fork_context_provider=_fork_context))

    # Assert
    payload = handle.kwargs['prompt']
    assert isinstance(payload, dict)
    messages = payload['messages']
    assert [type(item) for item in messages] == [HumanMessage, AIMessage, HumanMessage]
    assert [item.content for item in messages[:2]] == ['Первый вопрос', 'Первый ответ']
    assistant = messages[1]
    assert assistant.tool_calls == []
    assert assistant.additional_kwargs == {}
    assert '<user_request' in messages[2].content
    assert 'Новый вопрос' in messages[2].content
    assert handle.graph.calls == [{'configurable': {'thread_id': 'conv-fork'}}]
    assert events[-1].kind is EventKind.RUN_TERMINAL
    assert events[-1].payload['status'] == RunStatus.COMPLETED.value


async def test_fork_context_is_not_seeded_when_checkpoint_has_messages() -> None:
    """Checkpoint с историей получает обычный prompt и не дублирует контекст ветки."""
    # Arrange
    state = SimpleNamespace(values={'messages': [HumanMessage(content='Старое сообщение')]})
    handle = _FakeHandle(state=state)

    async def _fork_context(conversation_id: str, user_id: str) -> tuple[tuple[str, str], ...]:
        del conversation_id, user_id
        return (('user', 'Первый вопрос'), ('assistant', 'Первый ответ'))

    # Act
    await _collect_stream(_executor(handle, fork_context_provider=_fork_context))

    # Assert
    payload = handle.kwargs['prompt']
    assert isinstance(payload, dict)
    message = payload['messages'][-1]
    assert message.id == turn_marker_id('run-fork')
    assert 'Новый вопрос' in message.content
    assert [len(state.values['messages'])] == [1]


async def test_fork_context_provider_failure_falls_back_to_plain_prompt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой провайдера контекста ветки не теряет ход и логирует WARNING."""
    # Arrange
    handle = _FakeHandle(state=SimpleNamespace(values={}))

    async def _broken(_conversation_id: str, _user_id: str) -> tuple[tuple[str, str], ...]:
        raise RuntimeError('fork store down')

    # Act
    with caplog.at_level(logging.WARNING, logger='sisyphus.infrastructure.agent_runtime.fork_context'):
        events = await _collect_stream(_executor(handle, fork_context_provider=_broken))

    # Assert
    payload = handle.kwargs['prompt']
    assert isinstance(payload, dict)
    assert payload['messages'][-1].id == turn_marker_id('run-fork')
    assert events[-1].payload['status'] == RunStatus.COMPLETED.value
    records = [
        record for record in caplog.records if record.name == 'sisyphus.infrastructure.agent_runtime.fork_context'
    ]
    assert any('fork-контекст' in record.message for record in records)


async def test_checkpoint_check_failure_falls_back_to_plain_prompt(caplog: pytest.LogCaptureFixture) -> None:
    """Ошибка проверки checkpoint не рискует дублировать контекст и не теряет ход."""
    # Arrange
    handle = _FakeHandle(state_error=RuntimeError('checkpoint unavailable'))

    async def _fork_context(_conversation_id: str, _user_id: str) -> tuple[tuple[str, str], ...]:
        return (('user', 'Первый вопрос'), ('assistant', 'Первый ответ'))

    # Act
    with caplog.at_level(logging.WARNING, logger='sisyphus.infrastructure.agent_runtime.fork_context'):
        events = await _collect_stream(_executor(handle, fork_context_provider=_fork_context))

    # Assert
    payload = handle.kwargs['prompt']
    assert isinstance(payload, dict)
    assert payload['messages'][-1].id == turn_marker_id('run-fork')
    assert events[-1].payload['status'] == RunStatus.COMPLETED.value
    records = [
        record for record in caplog.records if record.name == 'sisyphus.infrastructure.agent_runtime.fork_context'
    ]
    assert any('checkpoint' in record.message for record in records)


async def test_resume_path_never_calls_fork_context_provider() -> None:
    """Продолжение прерванного запуска и HITL-resume идут своим путём без fork-seed."""
    # Arrange: checkpoint-resume через stream
    calls: list[str] = []

    async def _fork_context(conversation_id: str, user_id: str) -> tuple[tuple[str, str], ...]:
        calls.append(conversation_id)
        assert user_id == 'usr_1'
        return (('user', 'Первый вопрос'), ('assistant', 'Первый ответ'))

    handle = _FakeHandle(state=SimpleNamespace(values={}))
    checkpoint_request = RunRequest(
        agent_id='assistant',
        prompt='',
        user_id='usr_1',
        conversation_id='conv-fork',
        thread_id='conv-fork',
        run_id='run-fork',
        resume_from_checkpoint=True,
    )
    await _collect_stream(_executor(handle, fork_context_provider=_fork_context), checkpoint_request)

    # Act: HITL-resume
    resume_handle = _FakeResumeHandle()
    resume_request = ResumeRequest(
        run_id='run-resume',
        agent_id='assistant',
        user_id='usr_1',
        thread_id='conv-fork',
        conversation_id='conv-fork',
        decisions=({'decision': 'approve'},),
    )
    resume_events = [
        event async for event in _executor(resume_handle, fork_context_provider=_fork_context).resume(resume_request)
    ]

    # Assert
    assert handle.kwargs['prompt'] is None
    assert calls == []
    assert resume_events[-1].payload['status'] == RunStatus.COMPLETED.value
    assert len(resume_handle.graph.commands) == 1
    assert resume_handle.graph.commands[0].update is None
