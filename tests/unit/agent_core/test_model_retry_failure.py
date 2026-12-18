"""Исчерпание ретраев модели: ошибка наружу, а не `completed` с техтекстом."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from src.agent_core import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    build_agent,
)
from src.agent_core.agents import CapabilityDefaults, MiddlewareDependencies, build_main_middlewares
from src.agent_core.agents.middlewares import ModelRetryMiddleware, model_retry as model_retry_module
from src.agent_core.agents.middlewares.degraded import reset_degraded
from src.agent_core.agents.middlewares.loop_guard import reset_loop_guard
from src.agent_core.registry import AgentRegistry
from src.application.events import EventKind, RunStatus
from src.application.shared.dto import RunRequest
from src.infrastructure.agent_runtime import RegistryRunExecutor
from tests.unit.agent_core._fakes import ToolSupportingFakeModel
from tests.unit.agent_core._harness_helpers import _reset_harness_profiles

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage


class _ProviderStatusError(Exception):
    """Ответ провайдера с HTTP-статусом, как у SDK-исключения."""

    def __init__(self, status_code: int) -> None:
        super().__init__('provider said 503')
        self.status_code = status_code


class _FailingModel(ToolSupportingFakeModel):
    """Модель, каждый вызов которой завершается серверным отказом провайдера."""

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        del messages, stop, run_manager, kwargs
        raise _ProviderStatusError(503)


@pytest.mark.parametrize('with_fallback', [False, True])
def test_model_retry_middleware_always_raises_on_exhaustion(with_fallback: bool) -> None:
    """Исчерпание попыток всегда ошибка: fallback перехватывает её снаружи."""
    # Arrange
    fallback_model = ToolSupportingFakeModel(messages=iter(()))
    caps = AgentCapabilities(todo_list=False, summarization=False, model_retries=2)
    deps = MiddlewareDependencies(
        fallback_models=(fallback_model,) if with_fallback else (),
        primary_provider='ollama',
        fallback_providers=('vllm',) if with_fallback else (),
        allow_external_fallback=True,
    )

    # Act
    stack = build_main_middlewares(caps, deps=deps)

    # Assert
    retry = next(middleware for middleware in stack if getattr(middleware, 'name', '') == 'ModelRetryMiddleware')
    assert isinstance(retry, ModelRetryMiddleware)
    assert retry.on_failure == 'error'


async def test_exhausted_model_retries_fail_run_without_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без fallback исчерпание ретраев даёт `failed(provider_unavailable)`, а не `completed`."""
    # Arrange
    monkeypatch.setattr(model_retry_module, 'calculate_delay', lambda *args, **kwargs: 0.0)
    _reset_harness_profiles()
    reset_degraded()
    reset_loop_guard()
    runtime = AgentRuntimeConfig(
        capabilities=CapabilityDefaults(
            todo_list=False,
            summarization=False,
            filesystem_mode='none',
            model_retries=2,
            tool_retries=0,
        )
    )
    spec = AgentSpec(
        name='retry_failure_agent',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            summarization=False,
            filesystem_mode='none',
            model_retries=2,
            tool_retries=0,
        ),
    )
    handle = await build_agent(spec, model=_FailingModel(messages=iter(())), config=runtime, tracing=False)

    async def _resolve(_name: str) -> Any:
        return handle

    executor = RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_resolve)
    request = RunRequest(
        agent_id=spec.name,
        prompt='Привет',
        user_id='usr_1',
        conversation_id='conv-1',
        thread_id='conv-1',
        run_id='run-1',
    )

    # Act
    events = [event async for event in executor.stream(request)]

    # Assert
    terminal = events[-1]
    assert terminal.kind is EventKind.RUN_TERMINAL
    assert terminal.payload['status'] == RunStatus.FAILED.value
    assert terminal.payload['error']['code'] == 'provider_unavailable'
    assert 'Model call failed' not in terminal.payload['error']['message']
