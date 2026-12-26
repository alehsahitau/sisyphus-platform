"""Запросы групп ветвления: owner-scoped список и одна карточка."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.speculative_fork.views import build_fork_group_view

if TYPE_CHECKING:
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.runs.ports import RunRepositoryPort
    from src.application.speculative_fork.dto import ForkGroupView
    from src.application.speculative_fork.ports import ForkGroupRepositoryPort

__all__ = ['GetForkGroupQuery', 'ListForkGroupsQuery']

_MAX_LIMIT = 50


def _require_text(value: object, *, label: str) -> str:
    """Проверить непустую строку и вернуть её без краевых пробелов."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidCommandError(f'Не указан {label}.', details={'reason': 'required'})
    return value.strip()


class ListForkGroupsQuery:
    """Список групп ветвления владельца по разговору (от новых к старым)."""

    def __init__(
        self,
        *,
        groups: ForkGroupRepositoryPort,
        runs: RunRepositoryPort,
        conversations: ConversationRepositoryPort | None = None,
        enabled: bool = True,
    ) -> None:
        """Сохранить хранилища для сборки карточек и доступность ForkAdvisor."""
        self._groups = groups
        self._runs = runs
        self._conversations = conversations
        self._enabled = bool(enabled)

    @property
    def enabled(self) -> bool:
        """Включён ли слой ForkAdvisor на установке (UI не ждёт группу при выкл.)."""
        return self._enabled

    async def execute(
        self,
        *,
        user_id: str,
        conversation_id: str,
        limit: int = _MAX_LIMIT,
    ) -> tuple[ForkGroupView, ...]:
        """Вернуть группы только по разговору владельца; чужой — пустой список."""
        owner = _require_text(user_id, label='пользователь')
        conversation = _require_text(conversation_id, label='разговор')
        if not 1 <= limit <= _MAX_LIMIT:
            raise InvalidCommandError(
                f'Размер страницы должен быть в диапазоне 1..{_MAX_LIMIT}.',
                details={'reason': 'invalid_limit', 'limit': limit},
            )
        records = await self._groups.list_for_conversation(
            user_id=owner,
            conversation_id=conversation,
            limit=limit,
        )
        views: list[ForkGroupView] = []
        for record in records:
            branches = await self._groups.list_branches(record.group_id)
            views.append(
                await build_fork_group_view(
                    record,
                    branches=branches,
                    runs=self._runs,
                    conversations=self._conversations,
                )
            )
        return tuple(views)


class GetForkGroupQuery:
    """Одна карточка группы владельца; чужая/неизвестная — единый `NotFoundError`."""

    def __init__(
        self,
        *,
        groups: ForkGroupRepositoryPort,
        runs: RunRepositoryPort,
        conversations: ConversationRepositoryPort | None = None,
    ) -> None:
        """Сохранить хранилища для сборки карточки."""
        self._groups = groups
        self._runs = runs
        self._conversations = conversations

    async def execute(self, *, user_id: str, group_id: str) -> ForkGroupView:
        """Вернуть карточку группы владельца."""
        owner = _require_text(user_id, label='пользователь')
        target = _require_text(group_id, label='группа ветвления')
        record = await self._groups.get_for_user(user_id=owner, group_id=target)
        if record is None:
            raise NotFoundError('Группа ветвления не найдена.', details={'group_id': target})
        branches = await self._groups.list_branches(record.group_id)
        return await build_fork_group_view(
            record,
            branches=branches,
            runs=self._runs,
            conversations=self._conversations,
        )
