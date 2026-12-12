"""Оценки ответов ассистента: лайк/дизлайк как предпочтение пользователя.

Оценка не меняет ответ и не влияет на запуск. Сервер проверяет
владельца разговора и существование ответа запуска, поэтому клиентский
`run_id` не может оценить чужой ответ.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.conversations.dto import MessageFeedbackRecord
from src.application.errors import InvalidCommandError, NotFoundError

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.ports import ConversationRepositoryPort, MessageFeedbackStorePort

__all__ = ['ListMessageFeedbackQuery', 'RateAssistantMessageUseCase']

#: Допустимые оценки; `0` — снять оценку.
_FEEDBACK_RATINGS = frozenset({-1, 1})


async def _owned_conversation(
    conversations: ConversationRepositoryPort,
    *,
    actor: str,
    conversation_id: str,
) -> None:
    """Проверить владельца разговора, не подтверждая чужое существование."""
    conversation = await conversations.get(conversation_id)
    if conversation is None or conversation.user_id != actor:
        raise NotFoundError('Разговор не найден.', details={'conversation_id': conversation_id})


def _require_actor(user_id: str) -> str:
    """Проверить непустой идентификатор пользователя."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь для оценки ответа.')
    return user_id.strip()


class RateAssistantMessageUseCase:
    """Поставить, изменить или снять оценку ответа ассистента."""

    def __init__(
        self,
        *,
        conversations: ConversationRepositoryPort,
        feedback: MessageFeedbackStorePort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            conversations: Хранилище разговоров и сообщений (проверка ответа).
            feedback: Хранилище оценок.
            clock: Источник времени.
        """
        self._conversations = conversations
        self._feedback = feedback
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(
        self,
        *,
        user_id: str,
        conversation_id: str,
        run_id: str,
        rating: int,
    ) -> int:
        """Сохранить оценку и вернуть её действующее значение.

        Args:
            user_id: Владелец разговора (проверенный principal).
            conversation_id: Разговор.
            run_id: Запуск, породивший ответ.
            rating: `1`, `-1` или `0` (снять оценку).

        Returns:
            `1`, `-1` или `0`, если оценка снята.

        Raises:
            InvalidCommandError: Если идентификаторы пусты или `rating` вне набора.
            NotFoundError: Если разговор чужой или ответ запуска не найден.
        """
        actor = _require_actor(user_id)
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise InvalidCommandError('Не указан разговор.')
        if not isinstance(run_id, str) or not run_id.strip():
            raise InvalidCommandError('Не указан запуск для оценки.')
        if isinstance(rating, bool) or rating not in {*_FEEDBACK_RATINGS, 0}:
            raise InvalidCommandError('Оценка должна быть 1, -1 или 0.')

        target = conversation_id.strip()
        target_run = run_id.strip()
        await _owned_conversation(self._conversations, actor=actor, conversation_id=target)
        message = await self._conversations.get_message_by_run(target_run, role='assistant')
        if message is None or message.conversation_id != target:
            raise NotFoundError('Ответ не найден.', details={'run_id': target_run})

        if rating == 0:
            await self._feedback.delete(conversation_id=target, run_id=target_run, user_id=actor)
            return 0

        stored = await self._feedback.upsert(
            MessageFeedbackRecord(
                conversation_id=target,
                run_id=target_run,
                user_id=actor,
                rating=rating,
            ),
            now=self._clock(),
        )
        return stored.rating


class ListMessageFeedbackQuery:
    """Оценки разговора для восстановления кнопок после reload."""

    def __init__(self, *, conversations: ConversationRepositoryPort, feedback: MessageFeedbackStorePort) -> None:
        """Собрать запрос.

        Args:
            conversations: Хранилище разговоров (ACL владельца).
            feedback: Хранилище оценок.
        """
        self._conversations = conversations
        self._feedback = feedback

    async def execute(self, *, user_id: str, conversation_id: str) -> dict[str, int]:
        """Вернуть `run_id → rating` для разговора владельца.

        Raises:
            InvalidCommandError: Если идентификаторы пусты.
            NotFoundError: Если разговор не найден или чужой.
        """
        actor = _require_actor(user_id)
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise InvalidCommandError('Не указан разговор.')
        target = conversation_id.strip()
        await _owned_conversation(self._conversations, actor=actor, conversation_id=target)
        return await self._feedback.list_for_conversation(conversation_id=target, user_id=actor)
