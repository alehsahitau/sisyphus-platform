"""Оценки ответов ассистента: лайк/дизлайк как предпочтение пользователя.

Оценка не меняет ответ и не влияет на запуск. Сервер проверяет
владельца разговора и существование ответа запуска, поэтому клиентский
`run_id` не может оценить чужой ответ.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.conversations.dto import MessageFeedbackRecord
from src.application.errors import InvalidCommandError, NotFoundError

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.ports import (
        ConversationRepositoryPort,
        FeedbackAnnotationPort,
        MessageFeedbackStorePort,
        RunTraceLookupPort,
    )

__all__ = ['ListMessageFeedbackQuery', 'RateAssistantMessageUseCase']

_log = logging.getLogger(__name__)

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
        annotator: FeedbackAnnotationPort | None = None,
        trace_lookup: RunTraceLookupPort | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            conversations: Хранилище разговоров и сообщений (проверка ответа).
            feedback: Хранилище оценок.
            clock: Источник времени.
            annotator: Best-effort внешняя аннотация оценки; `None` — выключена.
            trace_lookup: Lookup сохранённого trace_id запуска; `None` — выключен.
        """
        self._conversations = conversations
        self._feedback = feedback
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._annotator = annotator
        self._trace_lookup = trace_lookup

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
            effective_rating = 0
        else:
            stored = await self._feedback.upsert(
                MessageFeedbackRecord(
                    conversation_id=target,
                    run_id=target_run,
                    user_id=actor,
                    rating=rating,
                ),
                now=self._clock(),
            )
            effective_rating = stored.rating
        await self._annotate_feedback(run_id=target_run, rating=effective_rating)
        return effective_rating

    async def _annotate_feedback(self, *, run_id: str, rating: int) -> None:
        """Опубликовать внешнюю аннотацию оценки, не влияя на результат сценария.

        Ожидание синхронное с коротким таймаутом адаптера: фоновая задача
        пережила бы запрос и могла остаться сиротой при остановке процесса,
        а цена — ограниченная задержка ответа UI при включённой опции.
        """
        if self._annotator is None or self._trace_lookup is None:
            return
        try:
            trace_id = await self._trace_lookup.get_trace_id(run_id)
            if not trace_id:
                return
            await self._annotator.annotate(trace_id=trace_id, run_id=run_id, rating=rating)
        except Exception as exc:  # noqa: BLE001 - аннотация не меняет оценку и не ломает сценарий
            _log.warning(
                'внешняя аннотация оценки не отправлена',
                extra={'error_type': type(exc).__name__},
            )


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
