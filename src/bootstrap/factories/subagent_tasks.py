"""Сборка durable-адаптера фоновых задач и checkpoint-порта доставки.

`assembly.py` собирает `SubagentTaskWiring` после run-стека и передаёт
`wiring.port` в `MiddlewareDependencies.subagent_tasks`, а реальный
`parent_deliveries` (checkpoint-адаптер) — в `RunStackDeps.parent_deliveries`.
Локальный адаптер для benchmark-контура собирается отдельно и не попадает в
продуктовые пути.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from src.agent_core.agents.middlewares.durable_subagents import create_durable_subagent_middleware
from src.infrastructure.agent_runtime.local_subagent_tasks import LocalSubagentTaskAdapter
from src.infrastructure.agent_runtime.subagent_tasks import (
    DurableSubagentTaskAdapter,
    RunContext,
)
from src.infrastructure.persistence.subagent_tasks.checkpoint import (
    CheckpointParentDeliveryAdapter,
    Stage4ParentDeliveryCheckpointAdapter,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from datetime import datetime

    from src.agent_core.agents.async_subagents import AsyncSubAgentSpec, SubagentTaskPort
    from src.agent_core.agents.middlewares.durable_subagents import DurableSubAgentMiddleware
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.subagent_tasks.ports import (
        SubagentParentDeliveryPort,
        SubagentTaskRepositoryPort,
    )
    from src.bootstrap.factories.runs import RunStack

__all__ = [
    'SubagentTaskWiring',
    'build_durable_subagent_middleware',
    'build_local_subagent_task_port',
    'build_parent_delivery_adapter',
    'build_subagent_task_wiring',
]


@dataclass(frozen=True, slots=True)
class SubagentTaskWiring:
    """Собранные адаптеры Stage 4 для подключения в composition root."""

    port: DurableSubagentTaskAdapter
    parent_deliveries: SubagentParentDeliveryPort


def build_subagent_task_wiring(
    *,
    run_stack: RunStack,
    subagent_tasks: SubagentTaskRepositoryPort,
    checkpointer: Any = None,
    conversations: ConversationRepositoryPort | None = None,
    clock: Callable[[], datetime] | None = None,
    run_context_provider: Callable[[], RunContext | None] | None = None,
) -> SubagentTaskWiring:
    """Собрать durable-порт и чтение `subagent_deliveries` из checkpoint.

    Args:
        run_stack: Собранный run-стек с use cases жизненного цикла задач.
        subagent_tasks: Хранилище задач (owner/conversation-проверки и ACK).
        checkpointer: Checkpointer LangGraph для восстановления ACK.
        conversations: Репозиторий разговоров для проверки владельца checkpoint.
        clock: Источник времени для ACK.
        run_context_provider: Источник серверного run-контекста; по умолчанию
            адаптер читает `configurable`/`log_context`.

    Raises:
        ValueError: В `RunStack` не собраны use cases фоновых задач.
    """
    start = getattr(run_stack, 'start_subagent_task_use_case', None)
    update = getattr(run_stack, 'update_subagent_task_use_case', None)
    cancel = getattr(run_stack, 'cancel_subagent_task_use_case', None)
    list_query = getattr(run_stack, 'list_subagent_tasks_query', None)
    get_query = getattr(run_stack, 'get_subagent_task_query', None)
    result_query = getattr(run_stack, 'get_subagent_task_result_query', None)
    missing = [
        name
        for name, value in (
            ('start_subagent_task_use_case', start),
            ('update_subagent_task_use_case', update),
            ('cancel_subagent_task_use_case', cancel),
            ('list_subagent_tasks_query', list_query),
            ('get_subagent_task_query', get_query),
            ('get_subagent_task_result_query', result_query),
        )
        if value is None
    ]
    if missing:
        raise ValueError(f'RunStack не содержит use cases фоновых задач: {missing}')
    port = DurableSubagentTaskAdapter(
        start=cast('Any', start),
        update=cast('Any', update),
        cancel=cast('Any', cancel),
        list_query=cast('Any', list_query),
        get_query=cast('Any', get_query),
        result_query=cast('Any', result_query),
        tasks=subagent_tasks,
        clock=clock,
        run_context_provider=run_context_provider,
    )
    parent_deliveries = build_parent_delivery_adapter(
        checkpointer=checkpointer,
        conversations=conversations,
    )
    return SubagentTaskWiring(port=port, parent_deliveries=parent_deliveries)


def build_parent_delivery_adapter(
    *,
    checkpointer: Any,
    conversations: ConversationRepositoryPort | None = None,
) -> SubagentParentDeliveryPort:
    """Собрать чтение `subagent_deliveries` из checkpoint либо безопасный fallback."""
    if checkpointer is None:
        return Stage4ParentDeliveryCheckpointAdapter()
    return CheckpointParentDeliveryAdapter(checkpointer=checkpointer, conversations=conversations)


def build_durable_subagent_middleware(
    *,
    port: SubagentTaskPort,
    subagents: Sequence[AsyncSubAgentSpec],
    max_outcomes: int = 10,
    max_result_chars: int = 6000,
    timeout_sec: float = 5.0,
    prompt_rules: str | None = None,
) -> DurableSubAgentMiddleware:
    """Собрать middleware фонового делегирования для явной проводки/тестов."""
    return create_durable_subagent_middleware(
        port=port,
        subagents=subagents,
        max_outcomes=max_outcomes,
        max_result_chars=max_result_chars,
        timeout_sec=timeout_sec,
        prompt_rules=prompt_rules,
    )


def build_local_subagent_task_port(
    *,
    runner: Callable[[str, str], Awaitable[str]],
    clock: Callable[[], datetime] | None = None,
    check_chunk_chars: int = 20_000,
    result_message_chars: int = 6000,
) -> LocalSubagentTaskAdapter:
    """Собрать локальный in-process порт для benchmark-wrapper и тестов."""
    return LocalSubagentTaskAdapter(
        runner=runner,
        clock=clock,
        check_chunk_chars=check_chunk_chars,
        result_message_chars=result_message_chars,
    )
