"""Согласованное открытие разговора (`GetConversationSnapshotQuery`)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.shared.query_limits import MAX_CONVERSATION_PAGE, MAX_EVENT_PAGE

if TYPE_CHECKING:
    from src.application.conversations.ports import ConversationReadModelPort
    from src.application.conversations.read_models import ConversationSnapshot

__all__ = ['GetConversationSnapshotQuery']


class GetConversationSnapshotQuery:
    """Собрать снимок разговора одной read-транзакцией.

    Кэшировать части по отдельности нельзя: история, активный запуск и журнал
    должны описывать один момент, иначе TUI/CLI увидит ответ без запуска или
    запуск без ответа.
    """

    def __init__(self, *, read_model: ConversationReadModelPort) -> None:
        """Собрать запрос.

        Args:
            read_model: Read-модель, открывающая одну согласованную транзакцию.
        """
        self._read_model = read_model

    async def execute(
        self,
        *,
        conversation_id: str,
        actor_user_id: str,
        message_limit: int = 50,
        event_limit: int = 200,
        after_seq: int = -1,
    ) -> ConversationSnapshot:
        """Вернуть снимок разговора владельца.

        Raises:
            InvalidCommandError: Пагинация вне диапазона.
            NotFoundError: Разговор чужой, отсутствует или удалён.
        """
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise InvalidCommandError('Не указан разговор.', details={'reason': 'invalid_pagination'})
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения разговора.')
        if not 1 <= message_limit <= MAX_CONVERSATION_PAGE:
            raise InvalidCommandError(
                f'Размер страницы сообщений должен быть в диапазоне 1..{MAX_CONVERSATION_PAGE}.',
                details={'reason': 'invalid_pagination', 'message_limit': message_limit},
            )
        if not 0 <= event_limit <= MAX_EVENT_PAGE:
            raise InvalidCommandError(
                f'Размер страницы событий должен быть в диапазоне 0..{MAX_EVENT_PAGE}.',
                details={'reason': 'invalid_pagination', 'event_limit': event_limit},
            )
        if after_seq < -1:
            raise InvalidCommandError(
                'Курсор событий не может быть меньше -1.',
                details={'reason': 'invalid_pagination', 'after_seq': after_seq},
            )

        snapshot = await self._read_model.read_snapshot(
            conversation_id=conversation_id.strip(),
            actor_user_id=actor_user_id.strip(),
            message_limit=message_limit,
            event_limit=event_limit,
            after_seq=after_seq,
        )
        if snapshot is None:
            raise NotFoundError('Разговор не найден.', details={'conversation_id': conversation_id})
        return snapshot
