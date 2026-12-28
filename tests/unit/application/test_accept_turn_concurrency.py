"""Конкурентная доставка одной команды не дублирует запись хода в историю."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
    InMemoryTurnAcceptUnitOfWork,
)

from src.agent_core.agents import AgentCapabilities, AgentSpec
from src.agent_core.registry import AgentRegistry
from src.application.conversations.history import ConversationHistoryService
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.turn import AcceptTurnUseCase
from src.application.shared.dto import SubmitTurnCommand

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

    from src.application.conversations.dto import MessageRecord
    from src.application.conversations.ports import ConversationRepositoryPort

_AGENT = 'assistant'
_HISTORY_DELAY_SEC = 0.05


class _SlowCountingHistory(ConversationHistoryService):
    """Считает записи хода и даёт второй доставке шанс вклиниться."""

    def __init__(self, *, conversations: InMemoryConversationRepository) -> None:
        super().__init__(conversations=conversations)
        self.user_calls = 0

    async def record_user_message(  # noqa: PLR0913 - явные поля записи хода
        self,
        *,
        conversation_id: str,
        user_id: str,
        thread_id: str,
        agent_id: str,
        run_id: str,
        content: str,
        message_id: str | None = None,
        conversations: ConversationRepositoryPort | None = None,
        conversation_kind: str = 'chat',
        metadata: Mapping[str, Any] | None = None,
    ) -> MessageRecord | None:
        """Записать ход, задержавшись между проверкой входа и его сохранением."""
        self.user_calls += 1
        await asyncio.sleep(_HISTORY_DELAY_SEC)
        return await super().record_user_message(
            conversation_id=conversation_id,
            user_id=user_id,
            thread_id=thread_id,
            agent_id=agent_id,
            run_id=run_id,
            content=content,
            message_id=message_id,
            conversations=conversations,
            conversation_kind=conversation_kind,
            metadata=metadata,
        )


def _spec() -> AgentSpec:
    return AgentSpec(
        name=_AGENT,
        system_prompt='x',
        provider='ollama',
        capabilities=AgentCapabilities(todo_list=False, summarization=False, filesystem_mode='none'),
    )


def _command() -> SubmitTurnCommand:
    return SubmitTurnCommand(
        user_id='usr_1',
        user_role='user',
        conversation_id='conv-1',
        thread_id='conv-1',
        prompt='Разбери задачу',
        modes={'agent': _AGENT},
        idempotency_key='msg-1',
    )


async def test_concurrent_delivery_writes_history_once() -> None:
    """Две одновременные доставки одного run пишут ход в историю только один раз."""
    conversations = InMemoryConversationRepository()
    history = _SlowCountingHistory(conversations=conversations)
    registry = AgentRegistry()
    registry.register(_spec())
    runs = InMemoryRunRepository()
    coordinator = RunCoordinator(
        runs=runs,
        events=InMemoryRunEventStore(),
        clock=lambda: datetime(2026, 11, 5, 12, 0, tzinfo=UTC),
    )
    use_case = AcceptTurnUseCase(
        selection=ResolveAgentSelectionUseCase(registry=registry),
        runs=coordinator,
        execution_mode='worker',
        unit_of_work=InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs),
        history=history,
        conversations=conversations,
    )

    first, second = await asyncio.gather(use_case.execute(_command()), use_case.execute(_command()))

    assert first.run_id == second.run_id
    assert history.user_calls == 1
    messages = await conversations.list_messages('conv-1', limit=10)
    assert len(messages) == 1
    assert messages[0].role == 'user'
    assert messages[0].content == 'Разбери задачу'
