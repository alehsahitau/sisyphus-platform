"""Запросы HITL-предложений: карточки по id, очередь решений и история.

UI не ходит в репозиторий напрямую: запросы отдают только предложения
запрошенного владельца и не меняют состояние.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.approvals.dto import DecisionHistoryEntry
from src.application.errors import InvalidCommandError
from src.application.shared.query_limits import MAX_WORKSPACE_PAGE

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.approvals.dto import Decision, Proposal
    from src.application.approvals.ports import ProposalRepositoryPort


class GetProposalsQuery:
    """Прочитать карточки HITL по id с проверкой владельца.

    UI не ходит в репозиторий напрямую: запрос отдаёт только предложения
    запрошенных запусков, читает их одним пакетным запросом и молча пропускает
    чужие/исчезнувшие id.
    """

    def __init__(self, *, proposals: ProposalRepositoryPort) -> None:
        """Собрать запрос.

        Args:
            proposals: Хранилище предложений.
        """
        self._proposals = proposals

    async def execute(
        self,
        *,
        proposal_ids: Sequence[str],
        actor_user_id: str,
    ) -> tuple[Proposal, ...]:
        """Вернуть предложения, принадлежащие actor'у.

        Args:
            proposal_ids: Идентификаторы из `approval.*`-событий.
            actor_user_id: Проверенный principal.

        Returns:
            Кортеж найденных и принадлежащих actor'у предложений.

        Raises:
            InvalidCommandError: Если `actor_user_id` пуст.
        """
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения предложений.')
        actor = actor_user_id.strip()
        ordered_ids = tuple(dict.fromkeys(proposal_ids))
        if not ordered_ids:
            return ()
        return await self._proposals.list_by_ids(ordered_ids, user_id=actor)


class ListPendingProposalsQuery:
    """Очередь решений владельца: `pending`-предложения без клиентской фильтрации."""

    def __init__(self, *, proposals: ProposalRepositoryPort) -> None:
        """Собрать запрос.

        Args:
            proposals: Хранилище предложений.
        """
        self._proposals = proposals

    async def execute(self, *, user_id: str, limit: int = 100) -> tuple[Proposal, ...]:
        """Вернуть ожидающие решения предложения пользователя.

        Args:
            user_id: Проверенный principal (владелец профиля).
            limit: Размер очереди (1..`MAX_WORKSPACE_PAGE`).

        Returns:
            Предложения в порядке создания.

        Raises:
            InvalidCommandError: Если `user_id` пуст или `limit` вне диапазона.
        """
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidCommandError('Не указан пользователь для очереди решений.')
        if not 1 <= limit <= MAX_WORKSPACE_PAGE:
            raise InvalidCommandError(
                f'Размер очереди должен быть в диапазоне 1..{MAX_WORKSPACE_PAGE}.',
                details={'limit': limit},
            )
        return await self._proposals.list_pending_for_user(user_id=user_id.strip(), limit=limit)


class ListProposalHistoryQuery:
    """История решений пользователя: все предложения, а не только pending."""

    def __init__(self, *, proposals: ProposalRepositoryPort) -> None:
        """Собрать запрос."""
        self._proposals = proposals

    async def execute(self, *, user_id: str, limit: int = 100) -> tuple[Proposal, ...]:
        """Вернуть предложения владельца, свежие сверху.

        Args:
            user_id: Проверенный principal (владелец профиля).
            limit: Размер страницы (1..`MAX_WORKSPACE_PAGE`).

        Returns:
            Предложения в порядке от новых к старым.

        Raises:
            InvalidCommandError: Если `user_id` пуст или `limit` вне диапазона.
        """
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidCommandError('Не указан пользователь для истории решений.')
        if not 1 <= limit <= MAX_WORKSPACE_PAGE:
            raise InvalidCommandError(f'Размер истории должен быть в диапазоне 1..{MAX_WORKSPACE_PAGE}.')
        return await self._proposals.list_recent_for_user(user_id=user_id.strip(), limit=limit)


class ListDecisionHistoryQuery:
    """История предложений владельца вместе с записанными решениями.

    Предложения читаются только по `user_id`; решения запрашиваются лишь для
    найденных `proposal_id`, поэтому чужое решение не попадает в ответ даже по
    известному идентификатору.
    """

    def __init__(self, *, proposals: ProposalRepositoryPort) -> None:
        """Собрать запрос.

        Args:
            proposals: Хранилище предложений и решений.
        """
        self._proposals = proposals

    async def execute(self, *, user_id: str, limit: int = 100) -> tuple[DecisionHistoryEntry, ...]:
        """Вернуть предложения владельца и их решения, свежие сверху.

        Args:
            user_id: Проверенный principal (владелец профиля).
            limit: Размер страницы (1..`MAX_WORKSPACE_PAGE`).

        Returns:
            Пары «предложение — решение»; у нерешённого `decision` равен `None`.

        Raises:
            InvalidCommandError: Если `user_id` пуст или `limit` вне диапазона.
        """
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidCommandError('Не указан пользователь для истории решений.')
        if not 1 <= limit <= MAX_WORKSPACE_PAGE:
            raise InvalidCommandError(f'Размер истории должен быть в диапазоне 1..{MAX_WORKSPACE_PAGE}.')
        proposals = await self._proposals.list_recent_for_user(user_id=user_id.strip(), limit=limit)
        if not proposals:
            return ()
        decisions = await self._proposals.get_decisions([item.proposal_id for item in proposals])
        return tuple(
            DecisionHistoryEntry(proposal=item, decision=decisions.get(item.proposal_id)) for item in proposals
        )


class GetProposalDecisionsQuery:
    """Записанные решения по набору предложений владельца (read-модель квитанций).

    Сначала предложения читаются с фильтром владельца; решения запрашиваются
    только для принадлежащих actor'у id. Чужой или отсутствующий id не
    раскрывает ни существование предложения, ни его решение.
    """

    def __init__(self, *, proposals: ProposalRepositoryPort) -> None:
        """Собрать запрос.

        Args:
            proposals: Хранилище предложений и решений.
        """
        self._proposals = proposals

    async def execute(
        self,
        *,
        proposal_ids: Sequence[str],
        actor_user_id: str,
    ) -> dict[str, Decision]:
        """Вернуть решения по принадлежащим actor'у предложениям.

        Args:
            proposal_ids: Идентификаторы из журнальных квитанций.
            actor_user_id: Проверенный principal.

        Returns:
            Отображение `proposal_id → решение`; чужие и нерешённые отсутствуют.

        Raises:
            InvalidCommandError: Если `actor_user_id` пуст.
        """
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения решений.')
        ordered_ids = tuple(dict.fromkeys(str(item) for item in proposal_ids if str(item)))
        if not ordered_ids:
            return {}
        owned = await self._proposals.list_by_ids(ordered_ids, user_id=actor_user_id.strip())
        if not owned:
            return {}
        owned_ids = {item.proposal_id for item in owned}
        decisions = await self._proposals.get_decisions(list(owned_ids))
        return {proposal_id: decision for proposal_id, decision in decisions.items() if proposal_id in owned_ids}


__all__ = [
    'MAX_WORKSPACE_PAGE',
    'GetProposalDecisionsQuery',
    'GetProposalsQuery',
    'ListDecisionHistoryQuery',
    'ListPendingProposalsQuery',
    'ListProposalHistoryQuery',
]
