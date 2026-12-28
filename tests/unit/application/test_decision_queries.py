"""Owner-scoped read-модели решений HITL: история и квитанции."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tests.support.storage.hitl_hitl_store import InMemoryProposalRepository

from src.application.approvals.dto import Decision, Proposal
from src.application.approvals.queries import GetProposalDecisionsQuery, ListDecisionHistoryQuery
from src.application.errors import InvalidCommandError

_USER = 'usr_owner'
_OTHER = 'usr_other'
_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)


def _proposal(
    proposal_id: str,
    *,
    user_id: str = _USER,
    created_at: datetime = _NOW,
) -> Proposal:
    return Proposal(
        proposal_id=proposal_id,
        run_id=f'run-{proposal_id}',
        conversation_id=f'conv-{proposal_id}',
        user_id=user_id,
        profile_id=user_id,
        section='summary',
        before_text='Старое.',
        after_text='Новое.',
        rationale='точнее',
        base_version=1,
        proposal_hash=f'hash-{proposal_id}',
        created_at=created_at,
        updated_at=created_at,
    )


async def _decide(
    proposals: InMemoryProposalRepository,
    proposal_id: str,
    *,
    decision: str,
    edited_after_text: str = '',
    comment: str = '',
) -> None:
    await proposals.decide(
        decision=Decision(
            decision_id=f'dec-{proposal_id}',
            proposal_id=proposal_id,
            actor_id=_USER,
            decision=decision,  # ty: ignore[invalid-argument-type]  # тест выбирает approve/reject
            comment=comment,
            edited_after_text=edited_after_text,
            created_at=_NOW,
        ),
        now=_NOW,
    )


async def test_decision_history_returns_owner_proposals_with_decisions() -> None:
    """История отдаёт решения владельца вместе с правкой и причиной отказа."""
    # Arrange
    proposals = InMemoryProposalRepository()
    await proposals.create(_proposal('own-old', created_at=_NOW - timedelta(minutes=1)))
    await proposals.create(_proposal('own-new', created_at=_NOW))
    await proposals.create(_proposal('foreign', user_id=_OTHER))
    await _decide(proposals, 'own-old', decision='approve', edited_after_text='Текст пользователя')
    await _decide(proposals, 'own-new', decision='reject', comment='Не подтверждено фактами')
    query = ListDecisionHistoryQuery(proposals=proposals)

    # Act
    own = await query.execute(user_id=_USER)
    other = await query.execute(user_id=_OTHER)

    # Assert
    assert [entry.proposal.proposal_id for entry in own] == ['own-new', 'own-old']
    assert own[0].decision is not None
    assert own[0].decision.comment == 'Не подтверждено фактами'
    assert own[0].decision.edited_after_text == ''
    assert own[1].decision is not None
    assert own[1].decision.edited_by_user is True
    assert own[1].decision.edited_after_text == 'Текст пользователя'
    assert [entry.proposal.proposal_id for entry in other] == ['foreign']
    assert other[0].decision is None


async def test_proposal_decisions_query_filters_foreign_and_missing_ids() -> None:
    """Решения читаются только по предложениям владельца; чужой id не раскрывается."""
    # Arrange
    proposals = InMemoryProposalRepository()
    await proposals.create(_proposal('own'))
    await proposals.create(_proposal('foreign', user_id=_OTHER))
    await _decide(proposals, 'own', decision='reject', comment='причина')
    await _decide(proposals, 'foreign', decision='approve', edited_after_text='чужой текст')
    query = GetProposalDecisionsQuery(proposals=proposals)

    # Act
    own = await query.execute(proposal_ids=('own', 'foreign', 'missing', 'own'), actor_user_id=_USER)
    other = await query.execute(proposal_ids=('own', 'foreign'), actor_user_id=_OTHER)
    empty = await query.execute(proposal_ids=(), actor_user_id=_USER)

    # Assert
    assert set(own) == {'own'}
    assert own['own'].comment == 'причина'
    assert own['own'].edited_after_text == ''
    assert set(other) == {'foreign'}
    assert other['foreign'].edited_after_text == 'чужой текст'
    assert empty == {}


@pytest.mark.parametrize(
    ('query_factory', 'kwargs'),
    [
        (lambda proposals: ListDecisionHistoryQuery(proposals=proposals), {'user_id': ' '}),
        (lambda proposals: ListDecisionHistoryQuery(proposals=proposals), {'user_id': _USER, 'limit': 0}),
        (
            lambda proposals: GetProposalDecisionsQuery(proposals=proposals),
            {'proposal_ids': ('p',), 'actor_user_id': ''},
        ),
    ],
)
async def test_decision_queries_validate_input(query_factory, kwargs) -> None:
    """Некорректный principal и предел отклоняются до чтения хранилища."""
    proposals = InMemoryProposalRepository()
    query = query_factory(proposals)

    with pytest.raises(InvalidCommandError):
        await query.execute(**kwargs)
