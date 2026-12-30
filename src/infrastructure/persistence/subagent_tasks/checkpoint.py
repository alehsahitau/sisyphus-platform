"""Чтение `subagent_deliveries` из последнего checkpoint родителя.

Адаптер нужен `WakeParentUseCase`: перед транзакцией пробуждения он
восстанавливает потерянные ACK из состояния графа (`thread_id ==
conversation_id`), чтобы падение после доставки не создало пустой
continuation-запуск. Состояние читается через LangGraph-checkpointer без
запуска графа; отсутствие checkpoint или канала означает пустое отображение.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.application.conversations.ports import ConversationRepositoryPort

__all__ = ['CheckpointParentDeliveryAdapter', 'Stage4ParentDeliveryCheckpointAdapter']


class CheckpointParentDeliveryAdapter:
    """Реальный адаптер порта `SubagentParentDeliveryPort` поверх checkpointer."""

    def __init__(
        self,
        *,
        checkpointer: Any,
        conversations: ConversationRepositoryPort | None = None,
    ) -> None:
        """Запомнить checkpointer и необязательную проверку владельца разговора.

        Args:
            checkpointer: `AsyncPostgresSaver`/`InMemorySaver` процесса.
            conversations: Репозиторий разговоров для проверки владельца; при
                `None` владелец проверяется вызывающим use case.
        """
        self._checkpointer = checkpointer
        self._conversations = conversations

    async def deliveries(self, *, user_id: str, conversation_id: str) -> Mapping[str, int]:
        """Вернуть доставленные поколения задач из последнего checkpoint треда."""
        empty: dict[str, int] = {}
        if self._checkpointer is None or not conversation_id:
            return empty
        if self._conversations is not None:
            conversation = await self._conversations.get(conversation_id)
            if conversation is None or conversation.user_id != user_id:
                return empty
        config = {'configurable': {'thread_id': conversation_id}}
        checkpoint_tuple = await self._checkpointer.aget_tuple(config)
        if checkpoint_tuple is None:
            return empty
        checkpoint = getattr(checkpoint_tuple, 'checkpoint', None)
        if not isinstance(checkpoint, Mapping):
            return empty
        channel_values = checkpoint.get('channel_values')
        if not isinstance(channel_values, Mapping):
            return empty
        return _normalize_deliveries(channel_values.get('subagent_deliveries'))


class Stage4ParentDeliveryCheckpointAdapter:
    """Совместимый адаптер этапа 4: без checkpointer возвращает пустое отображение.

    Stage 3 создаёт его без аргументов как безопасный fallback; после
    подключения реального checkpointer фабрика передаёт его сюда.
    """

    def __init__(
        self,
        *,
        checkpointer: Any = None,
        conversations: ConversationRepositoryPort | None = None,
    ) -> None:
        """Запомнить необязательные зависимости реального чтения."""
        self._delegate = (
            CheckpointParentDeliveryAdapter(checkpointer=checkpointer, conversations=conversations)
            if checkpointer is not None
            else None
        )

    async def deliveries(self, *, user_id: str, conversation_id: str) -> Mapping[str, int]:
        """Вернуть доставки из checkpoint либо пустое отображение без checkpointer."""
        if self._delegate is None:
            empty: dict[str, int] = {}
            return empty
        return await self._delegate.deliveries(user_id=user_id, conversation_id=conversation_id)


def _normalize_deliveries(raw: Any) -> dict[str, int]:
    """Оставить только корректные пары `task_id → generation`."""
    if not isinstance(raw, Mapping):
        return {}
    normalized: dict[str, int] = {}
    for task_id, generation in raw.items():
        if not isinstance(task_id, str) or not task_id:
            continue
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
            continue
        normalized[task_id] = generation
    return normalized
