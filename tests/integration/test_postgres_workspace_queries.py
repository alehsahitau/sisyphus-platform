"""Read-модели workspace на реальном PostgreSQL: очередь, история и resume-план."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from src.application.approvals.dto import Decision, DecisionValue, Proposal
from src.application.approvals.queries import (
    GetProposalDecisionsQuery,
    ListDecisionHistoryQuery,
    ListPendingProposalsQuery,
)
from src.application.errors import InvalidCommandError
from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.application.runs.queries import MAX_WORKSPACE_PAGE, GetRunResumePlanQuery, ListRunsQuery
from src.infrastructure.persistence import (
    PostgresProposalRepository,
    PostgresRunRepository,
)

_NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, prefix: str) -> None:
    """Удалить runs текущего прогона (proposals уходят каскадом)."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.runs WHERE run_id LIKE $1', f'{prefix}%')
        finally:
            await connection.close()

    registry.register(_cleanup)


def _run(
    run_id: str, *, user_id: str, status: RunStatus = RunStatus.COMPLETED, created_at: datetime = _NOW
) -> RunRecord:
    """Собрать запуск без журнала событий."""
    return RunRecord(
        run_id=run_id,
        conversation_id=f'{run_id}-conv',
        thread_id=f'{run_id}-conv',
        user_id=user_id,
        agent_id='assistant',
        status=status,
        created_at=created_at,
        updated_at=created_at,
    )


def _proposal(
    proposal_id: str,
    *,
    run_id: str,
    user_id: str,
    status_hash: str,
    batch_id: str = '',
    action_index: int = 0,
    created_at: datetime = _NOW,
) -> Proposal:
    """Собрать предложение с уникальным `(run_id, batch_id, proposal_hash)`."""
    return Proposal(
        proposal_id=proposal_id,
        run_id=run_id,
        conversation_id=f'{run_id}-conv',
        user_id=user_id,
        profile_id=user_id,
        section='summary',
        before_text='old',
        after_text='new',
        rationale='r',
        base_version=1,
        proposal_hash=status_hash,
        batch_id=batch_id,
        action_index=action_index,
        created_at=created_at,
        updated_at=created_at,
    )


async def _decide(
    proposals: PostgresProposalRepository,
    *,
    proposal_id: str,
    decision: DecisionValue,
    actor_id: str,
) -> None:
    """Зафиксировать решение пользователя по предложению."""
    await proposals.decide(
        decision=Decision(
            decision_id=f'd-{proposal_id}',
            proposal_id=proposal_id,
            actor_id=actor_id,
            decision=decision,
            created_at=_NOW,
        ),
        now=_NOW,
    )


def test_pending_queue_is_scoped_ordered_and_bounded_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Очередь отдаёт только pending владельца, в порядке создания и с limit."""
    ns = run_namespace
    owner = ns.user('workspace-owner')
    other = ns.user('workspace-other')
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, prefix)

    async def _scenario() -> tuple[list[str], list[str]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            proposals = PostgresProposalRepository(pool=pool)
            await runs.create(_run(ns.run('workspace'), user_id=owner))
            await proposals.create(
                _proposal(
                    ns.name('p-new'),
                    run_id=ns.run('workspace'),
                    user_id=owner,
                    status_hash='h1',
                    created_at=_NOW + timedelta(minutes=1),
                )
            )
            await proposals.create(
                _proposal(
                    ns.name('p-old'), run_id=ns.run('workspace'), user_id=owner, status_hash='h2', created_at=_NOW
                )
            )
            await proposals.create(
                _proposal(ns.name('p-foreign'), run_id=ns.run('workspace'), user_id=other, status_hash='h3')
            )
            approved = ns.name('p-approved')
            await proposals.create(_proposal(approved, run_id=ns.run('workspace'), user_id=owner, status_hash='h4'))
            await _decide(proposals, proposal_id=approved, decision='approve', actor_id=owner)

            query = ListPendingProposalsQuery(proposals=proposals)
            all_pending = await query.execute(user_id=owner)
            limited = await query.execute(user_id=owner, limit=1)
            return [item.proposal_id for item in all_pending], [item.proposal_id for item in limited]
        finally:
            await pool.close()

    all_pending, limited = selector_run(_scenario())

    assert all_pending == [ns.name('p-old'), ns.name('p-new')]
    assert limited == [ns.name('p-old')]


def test_decision_history_is_owner_scoped_with_edit_and_reject_reason_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """История и квитанции читают решения только владельца, сохраняя правку и причину."""
    ns = run_namespace
    owner = ns.user('workspace-decisions-owner')
    other = ns.user('workspace-decisions-other')
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, prefix)
    run_id = ns.run('decisions')

    async def _scenario() -> dict[str, Any]:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            proposals = PostgresProposalRepository(pool=pool)
            await runs.create(_run(run_id, user_id=owner))
            edited_id = ns.name('p-edited')
            rejected_id = ns.name('p-rejected')
            foreign_id = ns.name('p-foreign')
            await proposals.create(_proposal(edited_id, run_id=run_id, user_id=owner, status_hash='h1'))
            await proposals.create(
                _proposal(
                    rejected_id,
                    run_id=run_id,
                    user_id=owner,
                    status_hash='h2',
                    created_at=_NOW + timedelta(minutes=1),
                )
            )
            await proposals.create(_proposal(foreign_id, run_id=run_id, user_id=other, status_hash='h3'))
            await proposals.decide(
                decision=Decision(
                    decision_id=f'd-{edited_id}',
                    proposal_id=edited_id,
                    actor_id=owner,
                    decision='approve',
                    edited_after_text='Текст пользователя',
                    created_at=_NOW,
                ),
                now=_NOW,
            )
            await proposals.decide(
                decision=Decision(
                    decision_id=f'd-{rejected_id}',
                    proposal_id=rejected_id,
                    actor_id=owner,
                    decision='reject',
                    comment='Не подтверждено',
                    created_at=_NOW,
                ),
                now=_NOW,
            )
            await proposals.decide(
                decision=Decision(
                    decision_id=f'd-{foreign_id}',
                    proposal_id=foreign_id,
                    actor_id=other,
                    decision='approve',
                    edited_after_text='Чужой текст',
                    created_at=_NOW,
                ),
                now=_NOW,
            )
            history = await ListDecisionHistoryQuery(proposals=proposals).execute(user_id=owner)
            decisions = await GetProposalDecisionsQuery(proposals=proposals).execute(
                proposal_ids=(edited_id, rejected_id, foreign_id),
                actor_user_id=owner,
            )
            return {
                'history': [(entry.proposal.proposal_id, entry.decision) for entry in history],
                'decisions': decisions,
            }
        finally:
            await pool.close()

    result = selector_run(_scenario())
    history = result['history']
    decisions = result['decisions']

    assert [proposal_id for proposal_id, _ in history] == [ns.name('p-rejected'), ns.name('p-edited')]
    assert history[0][1] is not None
    assert history[0][1].comment == 'Не подтверждено'
    assert history[1][1] is not None
    assert history[1][1].edited_after_text == 'Текст пользователя'
    assert set(decisions) == {ns.name('p-edited'), ns.name('p-rejected')}
    assert decisions[ns.name('p-edited')].edited_after_text == 'Текст пользователя'
    assert decisions[ns.name('p-rejected')].comment == 'Не подтверждено'


def test_run_history_is_scoped_and_ordered_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """История запусков отдаёт только свои запуски от новых к старым; пустая — не ошибка."""
    ns = run_namespace
    owner = ns.user('workspace-runs-owner')
    other = ns.user('workspace-runs-other')
    _register_cleanup(cleanup_registry, ns.name(''))

    async def _scenario() -> tuple[list[str], list[str]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            await runs.create(_run(ns.run('run-old'), user_id=owner))
            await runs.create(_run(ns.run('run-new'), user_id=owner, created_at=_NOW + timedelta(minutes=1)))
            await runs.create(_run(ns.run('run-foreign'), user_id=other, created_at=_NOW + timedelta(minutes=2)))
            query = ListRunsQuery(runs=runs)
            own = await query.execute(user_id=owner)
            empty = await query.execute(user_id=ns.user('workspace-no-runs'))
            return [item.run_id for item in own], [item.run_id for item in empty]
        finally:
            await pool.close()

    own, empty = selector_run(_scenario())

    assert own == [ns.run('run-new'), ns.run('run-old')]
    assert empty == []


def test_resume_plan_selects_only_finished_current_batch_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """План собирает решения последнего batch'а; незавершённый и неоднозначный — без плана."""
    ns = run_namespace
    owner = ns.user('workspace-resume')
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, prefix)
    run_id = ns.run('resume')

    async def _scenario() -> dict[str, Any]:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            proposals = PostgresProposalRepository(pool=pool)
            await runs.create(_run(run_id, user_id=owner, status=RunStatus.AWAITING_DECISION))
            query = GetRunResumePlanQuery(runs=runs, proposals=proposals)

            await proposals.create(
                _proposal(
                    ns.name('p-first'),
                    run_id=run_id,
                    user_id=owner,
                    status_hash='h1',
                    batch_id='batch-1',
                    action_index=0,
                )
            )
            await proposals.create(
                _proposal(
                    ns.name('p-second'),
                    run_id=run_id,
                    user_id=owner,
                    status_hash='h2',
                    batch_id='batch-1',
                    action_index=1,
                )
            )
            await _decide(proposals, proposal_id=ns.name('p-first'), decision='approve', actor_id=owner)
            await _decide(proposals, proposal_id=ns.name('p-second'), decision='reject', actor_id=owner)
            ordered = await query.execute(run_id=run_id, actor_user_id=owner)

            await proposals.create(
                _proposal(
                    ns.name('p-pending'),
                    run_id=run_id,
                    user_id=owner,
                    status_hash='h3',
                    batch_id='batch-1',
                    action_index=2,
                )
            )
            incomplete = await query.execute(run_id=run_id, actor_user_id=owner)

            await runs.create(_run(ns.run('resume-active'), user_id=owner, status=RunStatus.ACCEPTED))
            non_waiting = await query.execute(run_id=ns.run('resume-active'), actor_user_id=owner)

            later = ns.run('resume-later')
            await runs.create(_run(later, user_id=owner, status=RunStatus.AWAITING_DECISION))
            await proposals.create(
                _proposal(
                    ns.name('p-old'),
                    run_id=later,
                    user_id=owner,
                    status_hash='h4',
                    batch_id='batch-old',
                    action_index=5,
                    created_at=_NOW,
                )
            )
            await proposals.create(
                _proposal(
                    ns.name('p-new-batch'),
                    run_id=later,
                    user_id=owner,
                    status_hash='h5',
                    batch_id='batch-new',
                    action_index=0,
                    created_at=_NOW + timedelta(minutes=1),
                )
            )
            await _decide(proposals, proposal_id=ns.name('p-old'), decision='approve', actor_id=owner)
            await _decide(proposals, proposal_id=ns.name('p-new-batch'), decision='reject', actor_id=owner)
            latest = await query.execute(run_id=later, actor_user_id=owner)

            ambiguous_run = ns.run('resume-ambiguous')
            await runs.create(_run(ambiguous_run, user_id=owner, status=RunStatus.AWAITING_DECISION))
            for index, batch_id in enumerate(('batch-a', 'batch-b')):
                proposal_id = ns.name(f'p-amb-{index}')
                await proposals.create(
                    _proposal(
                        proposal_id,
                        run_id=ambiguous_run,
                        user_id=owner,
                        status_hash=f'h-amb-{index}',
                        batch_id=batch_id,
                        action_index=0,
                    )
                )
                await _decide(proposals, proposal_id=proposal_id, decision='approve', actor_id=owner)
            ambiguous = await query.execute(run_id=ambiguous_run, actor_user_id=owner)

            return {
                'ordered': ordered.decisions if ordered is not None else None,
                'incomplete': incomplete,
                'non_waiting': non_waiting,
                'latest': latest.decisions if latest is not None else None,
                'ambiguous': ambiguous,
            }
        finally:
            await pool.close()

    result = selector_run(_scenario())

    assert result['ordered'] == ({'type': 'approve'}, {'type': 'reject', 'message': ''})
    assert result['incomplete'] is None
    assert result['non_waiting'] is None
    assert result['latest'] == ({'type': 'reject', 'message': ''},)
    assert result['ambiguous'] is None


def test_workspace_queries_validate_input_on_postgres(
    pg_pool_factory: Any,
    selector_run: Any,
) -> None:
    """Некорректный principal/limit отклоняется до чтения БД."""

    async def _scenario() -> list[str]:
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals = PostgresProposalRepository(pool=pool)
            runs = PostgresRunRepository(pool=pool)
            cases = (
                (ListPendingProposalsQuery(proposals=proposals), {'user_id': ' '}, 'Не указан'),
                (ListPendingProposalsQuery(proposals=proposals), {'user_id': 'u', 'limit': 0}, 'диапазоне'),
                (ListRunsQuery(runs=runs), {'user_id': ''}, 'Не указан'),
                (ListRunsQuery(runs=runs), {'user_id': 'u', 'limit': MAX_WORKSPACE_PAGE + 1}, 'диапазоне'),
            )
            for query, kwargs, expected in cases:
                with pytest.raises(InvalidCommandError, match=expected):
                    await query.execute(**kwargs)  # ty: ignore[invalid-argument-type]  # табличные кейсы с разными типами query
            return [expected for _, _, expected in cases]
        finally:
            await pool.close()

    executed = selector_run(_scenario())

    assert executed == ['Не указан', 'диапазоне', 'Не указан', 'диапазоне']
