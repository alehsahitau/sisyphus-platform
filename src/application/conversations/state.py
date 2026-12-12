"""Композитное состояние разговора для live-синхронизации (`GetConversationStateQuery`)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, NotFoundError

if TYPE_CHECKING:
    from src.application.conversations.dto import ConversationState
    from src.application.conversations.ports import ConversationReadModelPort

__all__ = ['GetConversationStateQuery']


class GetConversationStateQuery:
    """Прочитать короткое состояние разговора одной read-моделью.

    Запрос не собирает журнал и полный снимок: watcher вызывает его раз в
    секунду, поэтому в ответ входят только позиция истории и ссылки на запуски.
    """

    def __init__(self, *, read_model: ConversationReadModelPort) -> None:
        """Собрать запрос.

        Args:
            read_model: Read-модель состояния разговора.
        """
        self._read_model = read_model

    async def execute(self, *, conversation_id: str, actor_user_id: str) -> ConversationState:
        """Вернуть состояние разговора владельца.

        Raises:
            InvalidCommandError: Если идентификаторы пусты.
            NotFoundError: Разговор чужой, отсутствует или удалён (единый отказ).
        """
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise InvalidCommandError('Не указан разговор.')
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения разговора.')

        state = await self._read_model.read_state(
            conversation_id=conversation_id.strip(),
            actor_user_id=actor_user_id.strip(),
        )
        if state is None:
            raise NotFoundError('Разговор не найден.', details={'conversation_id': conversation_id})
        return state
