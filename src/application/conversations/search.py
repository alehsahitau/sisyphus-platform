"""Поиск разговоров по названию: read-only, только заголовки и без сообщений.

Пользовательский запрос превращается в экранированный LIKE-шаблон и передаётся
read-модели, которая применяет ACL владельца прямо в SQL. Сервис не фильтрует
результаты в Python: чужие и удалённые разговоры не попадают в выдачу даже при
ошибке фильтрации выше, потому что выборка ограничена `user_id` и
`deleted_at IS NULL` на уровне запроса.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError

if TYPE_CHECKING:
    from src.application.conversations.dto import SessionSearchHit
    from src.application.conversations.ports import ConversationReadModelPort

__all__ = [
    'DEFAULT_SESSION_SEARCH_LIMIT',
    'MAX_SESSION_SEARCH_LIMIT',
    'MAX_SESSION_SEARCH_QUERY_CHARS',
    'SessionSearchService',
    'escape_like_pattern',
]

#: Максимальная длина поисковой строки после обрезки крайних пробелов.
MAX_SESSION_SEARCH_QUERY_CHARS = 200

#: Верхняя граница выдачи: поиск по названиям — подсказка, а не выгрузка истории.
MAX_SESSION_SEARCH_LIMIT = 10

#: Лимит по умолчанию для инструмента агента.
DEFAULT_SESSION_SEARCH_LIMIT = 5


def escape_like_pattern(value: str) -> str:
    r"""Экранировать `\`, `%` и `_`, чтобы запрос искался как обычная подстрока."""
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


class SessionSearchService:
    """Искать неудалённые разговоры владельца по названию (read-only)."""

    def __init__(self, *, read_model: ConversationReadModelPort) -> None:
        """Сохранить read-модель, выполняющую owner-scoped выборку."""
        self._read_model = read_model

    async def search(
        self,
        *,
        user_id: str,
        query: str,
        limit: int = DEFAULT_SESSION_SEARCH_LIMIT,
    ) -> tuple[SessionSearchHit, ...]:
        """Найти разговоры владельца по подстроке заголовка (case-insensitive).

        Args:
            user_id: Проверенный principal владельца (ACL в SQL read-модели).
            query: Поисковая строка; обрезается по краям, 1..200 символов.
            limit: Число результатов, 1..10.

        Returns:
            Карточки найденных разговоров (`chat` и `research`) от новых к
            старым; пустой кортеж, если совпадений нет.

        Raises:
            InvalidCommandError: Пустой пользователь/запрос, слишком длинный
                запрос либо `limit` вне диапазона.
        """
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidCommandError('Не указан пользователь для поиска диалогов.')
        if not isinstance(query, str):
            raise InvalidCommandError('Запрос поиска диалогов должен быть строкой.')
        normalized = query.strip()
        if not normalized:
            raise InvalidCommandError('Запрос поиска диалогов пуст.')
        if len(normalized) > MAX_SESSION_SEARCH_QUERY_CHARS:
            raise InvalidCommandError(
                f'Запрос поиска диалогов длиннее {MAX_SESSION_SEARCH_QUERY_CHARS} символов.',
                details={'max_chars': MAX_SESSION_SEARCH_QUERY_CHARS},
            )
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_SESSION_SEARCH_LIMIT:
            raise InvalidCommandError(
                f'Лимит поиска диалогов должен быть в диапазоне 1..{MAX_SESSION_SEARCH_LIMIT}.',
                details={'limit': limit},
            )
        pattern = f'%{escape_like_pattern(normalized)}%'
        return await self._read_model.search_conversations_by_title(
            user_id=user_id.strip(),
            title_pattern=pattern,
            limit=limit,
        )
