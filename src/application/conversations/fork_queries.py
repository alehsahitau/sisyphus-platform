"""Запрос контекста ветки для первого запуска разговора-ветки."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.application.errors import ForbiddenError, InvalidCommandError

# Прикладной слой не импортирует infrastructure: namespace `src.*` подключён в setup_logging.
_log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from src.application.conversations.ports import ConversationRepositoryPort

__all__ = ['GetForkContextQuery']


class GetForkContextQuery:
    """Вернуть нормализованный контекст ветки по её `conversation_id`."""

    def __init__(self, *, conversations: ConversationRepositoryPort) -> None:
        """Сохранить хранилище разговоров, отдающее запись ветки."""
        self._conversations = conversations

    async def execute(self, conversation_id: str, actor_user_id: str) -> tuple[tuple[str, str], ...] | None:
        """Вернуть пары `(role, content)` только владельцу ветки.

        Владелец проверяется по самой ветке, а не только по `RunRequest`:
        контекст содержит пользовательские сообщения и не должен читаться по
        произвольному `conversation_id` в обход ACL.

        Raises:
            InvalidCommandError: Если идентификатор разговора или владельца пуст.
            ForbiddenError: Если ветка принадлежит другому пользователю.
        """
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise InvalidCommandError('Не указан разговор ветки.', details={'reason': 'invalid_conversation_id'})
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан владелец контекста ветки.', details={'reason': 'invalid_user_id'})
        key = conversation_id.strip()
        actor = actor_user_id.strip()
        fork = await self._conversations.get_fork(key)
        if fork is None:
            return None
        branch = await self._conversations.get(key)
        if branch is None:
            return None
        if branch.user_id != actor:
            _log.warning(
                'контекст ветки чужого разговора отклонён',
                extra={'user_id': actor, 'conversation_id': key, 'error_type': 'ForbiddenError'},
            )
            raise ForbiddenError('Ветка разговора принадлежит другому пользователю.')
        return fork.context_messages
