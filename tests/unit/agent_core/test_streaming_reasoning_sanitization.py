"""Streaming-граница: reasoning/`<think>` нормализуются до событий message/reasoning.delta."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

from src.agent_core import AgentCapabilities, AgentSpec, build_agent
from src.agent_core.agents.middlewares.degraded import reset_degraded
from src.agent_core.agents.middlewares.loop_guard import reset_loop_guard
from src.agent_core.registry import AgentRegistry
from src.application.events import EventKind
from src.application.shared.dto import RunRequest
from src.infrastructure.agent_runtime import RegistryRunExecutor
from tests.unit.agent_core._fakes import ToolSupportingFakeModel
from tests.unit.agent_core._harness_helpers import _reset_harness_profiles

_SECRET = 'sk-1234567890abcdef1234567890abcdef'  # noqa: S105 - тестовый секрет для маскирования


class _ThinkStreamingModel(ToolSupportingFakeModel):
    """Fake-модель, отдающая `<think>`-блок и reasoning_content с секретом."""

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        del messages, stop, run_manager, kwargs
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content=f'<think>секрет {_SECRET}</think>Видимый ответ',
                        additional_kwargs={'reasoning_content': f'reasoning {_SECRET}'},
                    )
                )
            ]
        )

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        del messages, stop, run_manager, kwargs
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content='<thi',
                additional_kwargs={'reasoning_content': f'reasoning {_SECRET}'},
            )
        )
        yield ChatGenerationChunk(message=AIMessageChunk(content='nk>секрет '))
        yield ChatGenerationChunk(message=AIMessageChunk(content=f'{_SECRET}</think>Видимый ответ'))


async def test_stream_deltas_do_not_leak_think_tags_or_reasoning_secrets() -> None:
    """`message.delta` не содержит `<think>`, а `reasoning.delta` замаскирован."""
    # Arrange
    _reset_harness_profiles()
    reset_degraded()
    reset_loop_guard()
    model = _ThinkStreamingModel(messages=iter(()))
    spec = AgentSpec(
        name='stream_sanitize_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            summarization=False,
            filesystem_mode='none',
            model_retries=0,
            tool_retries=0,
        ),
    )
    handle = await build_agent(spec, model=model, tracing=False)

    async def _resolve(_name: str) -> Any:
        return handle

    executor = RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_resolve)
    request = RunRequest(
        agent_id=spec.name,
        prompt='Привет',
        user_id='usr-stream',
        conversation_id='conv-stream',
        thread_id='conv-stream',
        run_id='run-stream',
    )

    # Act
    events = [event async for event in executor.stream(request)]

    # Assert
    message_deltas = ''.join(
        str(event.payload.get('text', '')) for event in events if event.kind is EventKind.MESSAGE_DELTA
    )
    reasoning_deltas = ''.join(
        str(event.payload.get('text', '')) for event in events if event.kind is EventKind.REASONING_DELTA
    )
    assert 'Видимый ответ' in message_deltas
    assert '<think' not in message_deltas.lower()
    assert _SECRET not in message_deltas
    assert _SECRET not in reasoning_deltas
    assert '<API_KEY>' in reasoning_deltas
