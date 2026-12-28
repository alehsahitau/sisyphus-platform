"""Валидация запросов HITL до обращения к хранилищу."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from src.application.approvals.dto import Decision, Proposal
from src.application.approvals.queries import (
    GetProposalDecisionsQuery,
    GetProposalsQuery,
    ListDecisionHistoryQuery,
    ListPendingProposalsQuery,
    ListProposalHistoryQuery,
)
from src.application.errors import InvalidCommandError
from src.application.shared.query_limits import MAX_WORKSPACE_PAGE

if TYPE_CHECKING:
    from collections.abc import Sequence

_USER = 'usr_owner'
_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)


class _RecordingProposals:
    """Фейковый репозиторий предложений: пишет вызовы и отдаёт заданные данные."""

    def __init__(
        self,
        *,
        owned: tuple[Proposal, ...] = (),
        decisions: dict[str, Decision] | None = None,
    ) -> None:
        self.owned = owned
        self.decisions = dict(decisions or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_by_ids(self, proposal_ids: Sequence[str], *, user_id: str) -> tuple[Proposal, ...]:
        self.calls.append(('list_by_ids', {'proposal_ids': tuple(proposal_ids), 'user_id': user_id}))
        wanted = set(proposal_ids)
        return tuple(item for item in self.owned if item.proposal_id in wanted)

    async def list_pending_for_user(self, *, user_id: str, limit: int) -> tuple[Proposal, ...]:
        self.calls.append(('list_pending_for_user', {'user_id': user_id, 'limit': limit}))
        return self.owned[:limit]

    async def list_recent_for_user(self, *, user_id: str, limit: int) -> tuple[Proposal, ...]:
        self.calls.append(('list_recent_for_user', {'user_id': user_id, 'limit': limit}))
        return self.owned[:limit]

    async def get_decisions(self, proposal_ids: Sequence[str]) -> dict[str, Decision]:
        self.calls.append(('get_decisions', {'proposal_ids': tuple(proposal_ids)}))
        wanted = set(proposal_ids)
        return {key: value for key, value in self.decisions.items() if key in wanted}


def _proposals(**kwargs: Any) -> Any:
    """Вернуть фейковый репозиторий как порт без дублирования всех методов."""
    return _RecordingProposals(**kwargs)


def _proposal(proposal_id: str, *, user_id: str = _USER) -> Proposal:
    return Proposal(
        proposal_id=proposal_id,
        run_id=f'run-{proposal_id}',
        conversation_id=f'conv-{proposal_id}',
        user_id=user_id,
        profile_id=user_id,
        section='mcp_tool',
        before_text='',
        after_text='{"tool": "send_message"}',
        rationale='вызов инструмента',
        base_version=1,
        proposal_hash=f'hash-{proposal_id}',
        created_at=_NOW,
        updated_at=_NOW,
    )


def _decision(proposal_id: str) -> Decision:
    return Decision(
        decision_id=f'dec-{proposal_id}',
        proposal_id=proposal_id,
        actor_id=_USER,
        decision='approve',
        created_at=_NOW,
    )


_LIST_QUERY_FACTORIES = [
    pytest.param(lambda proposals: ListPendingProposalsQuery(proposals=proposals), id='pending'),
    pytest.param(lambda proposals: ListProposalHistoryQuery(proposals=proposals), id='history'),
    pytest.param(lambda proposals: ListDecisionHistoryQuery(proposals=proposals), id='decision-history'),
]

_LIST_QUERY_METHODS = [
    pytest.param(
        lambda proposals: ListPendingProposalsQuery(proposals=proposals),
        'list_pending_for_user',
        id='pending',
    ),
    pytest.param(
        lambda proposals: ListProposalHistoryQuery(proposals=proposals),
        'list_recent_for_user',
        id='history',
    ),
    pytest.param(
        lambda proposals: ListDecisionHistoryQuery(proposals=proposals),
        'list_recent_for_user',
        id='decision-history',
    ),
]


@pytest.mark.parametrize('actor', ['', '   ', None])
async def test_get_proposals_query_rejects_blank_actor(actor: Any) -> None:
    """Пустой principal отклоняется до чтения предложений."""
    # Arrange
    proposals = _proposals()

    # Act / Assert
    with pytest.raises(InvalidCommandError, match='Не указан пользователь'):
        await GetProposalsQuery(proposals=proposals).execute(proposal_ids=('p1',), actor_user_id=actor)
    assert proposals.calls == []


async def test_get_proposals_query_empty_ids_returns_empty_without_repository() -> None:
    """Пустой список id не ходит в репозиторий."""
    # Arrange
    proposals = _proposals(owned=(_proposal('p1'),))

    # Act
    result = await GetProposalsQuery(proposals=proposals).execute(proposal_ids=(), actor_user_id=' usr ')

    # Assert
    assert result == ()
    assert proposals.calls == []


async def test_get_proposals_query_deduplicates_ids_and_strips_actor() -> None:
    """Порядок id сохраняется без дублей, principal нормализуется."""
    # Arrange
    proposals = _proposals(owned=(_proposal('p2'), _proposal('p1')))

    # Act
    result = await GetProposalsQuery(proposals=proposals).execute(
        proposal_ids=('p2', 'p1', 'p2'),
        actor_user_id=' usr ',
    )

    # Assert
    assert [item.proposal_id for item in result] == ['p2', 'p1']
    assert proposals.calls == [
        ('list_by_ids', {'proposal_ids': ('p2', 'p1'), 'user_id': 'usr'}),
    ]


@pytest.mark.parametrize('factory', _LIST_QUERY_FACTORIES)
@pytest.mark.parametrize('user_id', ['', '   ', None])
async def test_list_queries_reject_blank_user(factory: Any, user_id: Any) -> None:
    """Очередь, история и история решений требуют подтверждённого владельца."""
    # Arrange
    proposals = _proposals()

    # Act / Assert
    with pytest.raises(InvalidCommandError, match='Не указан пользователь'):
        await factory(proposals).execute(user_id=user_id)
    assert proposals.calls == []


@pytest.mark.parametrize('factory', _LIST_QUERY_FACTORIES)
@pytest.mark.parametrize('limit', [0, -1, MAX_WORKSPACE_PAGE + 1, 10_000])
async def test_list_queries_reject_limit_out_of_range(factory: Any, limit: int) -> None:
    """Размер страницы вне 1..MAX_WORKSPACE_PAGE отклоняется до чтения."""
    # Arrange
    proposals = _proposals()

    # Act / Assert
    with pytest.raises(InvalidCommandError, match='диапазоне'):
        await factory(proposals).execute(user_id=_USER, limit=limit)
    assert proposals.calls == []


@pytest.mark.parametrize(('factory', 'method'), _LIST_QUERY_METHODS)
@pytest.mark.parametrize('limit', [1, MAX_WORKSPACE_PAGE])
async def test_list_queries_accept_limit_boundaries(factory: Any, method: str, limit: int) -> None:
    """Границы 1 и MAX_WORKSPACE_PAGE допустимы, владелец передаётся нормализованным."""
    # Arrange
    proposals = _proposals(owned=())

    # Act
    result = await factory(proposals).execute(user_id=' usr_trim ', limit=limit)

    # Assert
    assert result == ()
    assert proposals.calls == [(method, {'user_id': 'usr_trim', 'limit': limit})]


async def test_list_decision_history_skips_decisions_for_empty_page() -> None:
    """Пустая страница истории не вызывает отдельный запрос решений."""
    # Arrange
    proposals = _proposals(owned=())

    # Act
    result = await ListDecisionHistoryQuery(proposals=proposals).execute(user_id=_USER, limit=10)

    # Assert
    assert result == ()
    assert [name for name, _ in proposals.calls] == ['list_recent_for_user']


@pytest.mark.parametrize('actor', ['', '   ', None])
async def test_get_proposal_decisions_query_rejects_blank_actor(actor: Any) -> None:
    """Квитанции решений не читаются без подтверждённого principal."""
    # Arrange
    proposals = _proposals()

    # Act / Assert
    with pytest.raises(InvalidCommandError, match='Не указан пользователь'):
        await GetProposalDecisionsQuery(proposals=proposals).execute(proposal_ids=('p1',), actor_user_id=actor)
    assert proposals.calls == []


@pytest.mark.parametrize('proposal_ids', [(), ('',), ('', '')])
async def test_get_proposal_decisions_query_empty_ids_returns_empty_without_repository(
    proposal_ids: tuple[str, ...],
) -> None:
    """Пустые и пробельные id не запускают чтение предложений и решений."""
    # Arrange
    proposals = _proposals(owned=(_proposal('p1'),))

    # Act
    result = await GetProposalDecisionsQuery(proposals=proposals).execute(
        proposal_ids=proposal_ids,
        actor_user_id=_USER,
    )

    # Assert
    assert result == {}
    assert proposals.calls == []


async def test_get_proposal_decisions_query_filters_ids_and_owned_decisions() -> None:
    """Дубли и пустые id отфильтрованы; чужие/нерешённые решения не попадают в ответ."""
    # Arrange
    proposals = _proposals(
        owned=(_proposal('p2'), _proposal('p1')),
        decisions={_decision('p2').proposal_id: _decision('p2'), 'foreign': _decision('foreign')},
    )

    # Act
    result = await GetProposalDecisionsQuery(proposals=proposals).execute(
        proposal_ids=('p2', 'p1', 'p2', ''),
        actor_user_id=' usr ',
    )

    # Assert
    assert set(result) == {'p2'}
    assert result['p2'].decision == 'approve'
    assert proposals.calls[0] == (
        'list_by_ids',
        {'proposal_ids': ('p2', 'p1'), 'user_id': 'usr'},
    )
    assert proposals.calls[1][0] == 'get_decisions'
    assert set(proposals.calls[1][1]['proposal_ids']) == {'p2', 'p1'}


async def test_get_proposal_decisions_query_skips_decisions_when_nothing_owned() -> None:
    """Если предложения не принадлежат actor'у, решения не запрашиваются."""
    # Arrange
    proposals = _proposals(owned=())

    # Act
    result = await GetProposalDecisionsQuery(proposals=proposals).execute(
        proposal_ids=('foreign',),
        actor_user_id=_USER,
    )

    # Assert
    assert result == {}
    assert [name for name, _ in proposals.calls] == ['list_by_ids']
