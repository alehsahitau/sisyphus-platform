"""Запросы истории разговоров: список разговоров и страница сообщений.

Ownership проверяется здесь, а не в UI: запрос возвращает только данные
запрошенного пользователя и не меняет состояние.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.conversations.dto import ConversationPage, ConversationSummary, MessagePage
from src.application.errors import ForbiddenError, InvalidCommandError, NotFoundError
from src.application.shared.query_limits import MAX_CONVERSATION_PAGE

if TYPE_CHECKING:
    from src.application.conversations.dto import ConversationRecord
    from src.application.conversations.ports import ConversationReadModelPort, ConversationRepositoryPort


class ListConversationsQuery:
    """Список разговоров пользователя (для боковой панели UI)."""

    def __init__(self, *, conversations: ConversationRepositoryPort) -> None:
        """Собрать запрос.

        Args:
            conversations: Хранилище истории разговоров.
        """
        self._conversations = conversations

    async def execute(self, *, user_id: str, limit: int = 50) -> tuple[ConversationRecord, ...]:
        """Вернуть разговоры пользователя от новых к старым.

        Args:
            user_id: Владелец разговоров (ACL).
            limit: Размер страницы (1..`MAX_CONVERSATION_PAGE`).

        Returns:
            Кортеж разговоров; пустой, если истории нет.

        Raises:
            InvalidCommandError: Если `user_id` пуст или `limit` вне диапазона.
        """
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения истории.')
        if not 1 <= limit <= MAX_CONVERSATION_PAGE:
            raise InvalidCommandError(
                f'Размер страницы должен быть в диапазоне 1..{MAX_CONVERSATION_PAGE}.',
                details={'limit': limit},
            )
        return await self._conversations.list_for_user(user_id=user_id.strip(), limit=limit)


class GetConversationPageQuery:
    """Сообщения выбранного разговора с проверкой владельца."""

    def __init__(self, *, conversations: ConversationRepositoryPort) -> None:
        """Собрать запрос.

        Args:
            conversations: Хранилище истории разговоров.
        """
        self._conversations = conversations

    async def execute(
        self,
        *,
        user_id: str,
        conversation_id: str,
        limit: int = MAX_CONVERSATION_PAGE,
    ) -> ConversationPage:
        """Вернуть последние сообщения разговора в порядке `seq`.

        Args:
            user_id: Запрашивающий пользователь (ACL).
            conversation_id: Разговор.
            limit: Размер страницы (1..`MAX_CONVERSATION_PAGE`).

        Returns:
            Метаданные разговора и его сообщения.

        Raises:
            InvalidCommandError: Если идентификаторы пусты или `limit` вне диапазона.
            NotFoundError: Если разговор не найден.
            ForbiddenError: Если разговор принадлежит другому пользователю.
        """
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения истории.')
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise InvalidCommandError('Не указан разговор.')
        if not 1 <= limit <= MAX_CONVERSATION_PAGE:
            raise InvalidCommandError(
                f'Размер страницы должен быть в диапазоне 1..{MAX_CONVERSATION_PAGE}.',
                details={'limit': limit},
            )

        actor = user_id.strip()
        conversation = await self._conversations.get(conversation_id)
        if conversation is None:
            raise NotFoundError('Разговор не найден.', details={'conversation_id': conversation_id})
        if conversation.user_id != actor:
            raise ForbiddenError('История другого пользователя недоступна.')
        messages = await self._conversations.list_messages(conversation_id, limit=limit)
        fork_record = await self._conversations.get_fork(conversation_id)
        return ConversationPage(
            conversation=conversation,
            messages=messages,
            fork=fork_record.to_view() if fork_record is not None else None,
        )


__all__ = [
    'MAX_CONVERSATION_PAGE',
    'GetConversationMessagesQuery',
    'GetConversationPageQuery',
    'ListConversationSummariesQuery',
    'ListConversationsQuery',
]


class ListConversationSummariesQuery:
    """Список разговоров с `last_message_seq` (read-модель, без N+1)."""

    def __init__(self, *, read_model: ConversationReadModelPort) -> None:
        """Собрать запрос.

        Args:
            read_model: Read-модель списка разговоров.
        """
        self._read_model = read_model

    async def execute(self, *, actor_user_id: str, limit: int = 50) -> tuple[ConversationSummary, ...]:
        """Вернуть строки списка разговоров владельца от новых к старым.

        Raises:
            InvalidCommandError: Если actor пуст или `limit` вне диапазона.
        """
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения истории.')
        if not 1 <= limit <= MAX_CONVERSATION_PAGE:
            raise InvalidCommandError(
                f'Размер страницы должен быть в диапазоне 1..{MAX_CONVERSATION_PAGE}.',
                details={'limit': limit},
            )
        return await self._read_model.list_conversations(user_id=actor_user_id.strip(), limit=limit)


class GetConversationMessagesQuery:
    """Курсорная страница истории; порядок стабилен по `seq`.

    Чужой, неизвестный и tombstone-разговор неразличимы: все три дают
    `NotFoundError`, чтобы HTTP-граница отвечала единым 404.
    """

    def __init__(self, *, conversations: ConversationRepositoryPort) -> None:
        """Собрать запрос.

        Args:
            conversations: Хранилище истории (ACL владельца).
        """
        self._conversations = conversations

    async def execute(
        self,
        *,
        conversation_id: str,
        actor_user_id: str,
        before_seq: int | None = None,
        limit: int = 50,
    ) -> MessagePage:
        """Вернуть страницу истории разговора.

        Args:
            conversation_id: Разговор.
            actor_user_id: Проверенный principal (ACL).
            before_seq: Курсор `seq < before_seq` (`None` — последняя страница).
            limit: Размер страницы (1..`MAX_CONVERSATION_PAGE`).

        Returns:
            Страница с `has_more`, `next_before_seq` и полным `message_seq`.

        Raises:
            InvalidCommandError: Пустые идентификаторы или пагинация вне диапазона.
            NotFoundError: Разговор чужой, отсутствует или удалён.
        """
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения истории.')
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise InvalidCommandError('Не указан разговор.')
        if before_seq is not None and before_seq < 0:
            raise InvalidCommandError(
                'Курсор истории не может быть отрицательным.',
                details={'reason': 'invalid_pagination', 'before_seq': before_seq},
            )
        if not 1 <= limit <= MAX_CONVERSATION_PAGE:
            raise InvalidCommandError(
                f'Размер страницы должен быть в диапазоне 1..{MAX_CONVERSATION_PAGE}.',
                details={'limit': limit},
            )

        actor = actor_user_id.strip()
        conversation = await self._conversations.get(conversation_id.strip())
        if conversation is None or conversation.user_id != actor:
            raise NotFoundError('Разговор не найден.', details={'conversation_id': conversation_id})

        if before_seq is None:
            fetched = await self._conversations.list_messages(conversation_id, limit=limit + 1)
        else:
            fetched = await self._conversations.list_messages_before(
                conversation_id, before_seq=before_seq, limit=limit + 1
            )

        has_more = len(fetched) > limit
        messages = fetched[-limit:] if has_more else fetched
        next_before_seq = messages[0].seq if has_more and messages else None
        message_seq = await self._conversations.last_message_seq(conversation_id)
        return MessagePage(
            conversation_id=conversation_id,
            messages=tuple(messages),
            has_more=has_more,
            next_before_seq=next_before_seq,
            message_seq=message_seq,
        )
