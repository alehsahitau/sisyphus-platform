"""Интеграционные тесты UoW решения HITL на PostgreSQL.

Проверяют, что approve/reject, запись решения и проверка состояния запуска
применяются одной транзакцией с `FOR UPDATE`, а конфликт/неверный run не
оставляют следов. Решение не мутирует пользовательские данные: карточка
разрешает side effect при продолжении запуска.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import asyncpg
import pytest

from src.application.approvals.dto import Proposal
from src.application.approvals.resolve_approval import ResolveApprovalUseCase
from src.application.approvals.resume_run import ResumeCommand, ResumeRunUseCase
from src.application.errors import AlreadyResolvedError, BusyError, InvalidCommandError
from src.application.events import RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.queries import GetRunResumePlanQuery
from src.infrastructure.persistence import (
    PostgresProposalDecisionUnitOfWork,
    PostgresProposalRepository,
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
)

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить запуски текущего прогона (предложения и решения уходят каскадом)."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.runs WHERE run_id LIKE $1', ns.like)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _seed_run(
    connect: Any,
    *,
    run_id: str,
    conversation: str,
    user_id: str,
    status: RunStatus = RunStatus.AWAITING_DECISION,
) -> None:
    """Создать строку запуска (нужна для FK предложений)."""
    connection = await connect()
    try:
        await connection.execute(
            """
            INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status)
            VALUES ($1, $2, $2, $3, 'agent', $4)
            ON CONFLICT (run_id) DO NOTHING
            """,
            run_id,
            conversation,
            user_id,
            status.value,
        )
    finally:
        await connection.close()


def _proposal(
    *,
    proposal_id: str,
    run_id: str,
    conversation: str,
    user_id: str,
    batch_id: str = '',
    action_index: int = 0,
) -> Proposal:
    """Собрать pending-предложение вызова внешнего инструмента."""
    return Proposal(
        proposal_id=proposal_id,
        run_id=run_id,
        conversation_id=conversation,
        user_id=user_id,
        profile_id=user_id,
        section='mcp_tool',
        before_text='',
        after_text='{"a": 1}',
        rationale='Вызов внешнего инструмента',
        base_version=0,
        proposal_hash=f'hash-{proposal_id}',
        batch_id=batch_id,
        action_index=action_index,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _open(pool: Any, *, user_id: str) -> tuple[PostgresProposalRepository, ResolveApprovalUseCase]:
    """Собрать адаптер предложений и сценарий решения на общем пуле."""
    return (
        PostgresProposalRepository(pool=pool),
        ResolveApprovalUseCase(
            uow=PostgresProposalDecisionUnitOfWork(pool=pool),
            clock=lambda: _NOW,
            # Идентификаторы решений обязаны быть уникальными: batch из
            # нескольких предложений берёт по одному id на каждое решение.
            id_factory=lambda: uuid4().hex,
            approval_ttl=timedelta(hours=24),
        ),
    )


def test_approve_records_decision_and_repeat_is_idempotent(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Approve фиксирует решение; повтор с другим решением возвращает сохранённое."""
    ns = run_namespace
    run_id = ns.run('uow-ok')
    conversation = ns.conversation('hitl-uow')
    user_id = ns.user('hitl-uow')
    proposal_id = f'{ns.name("prop")}-ok'

    async def _scenario() -> tuple[str, str, str, str | None]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals, resolve = _open(pool, user_id=user_id)
            await proposals.create(
                _proposal(proposal_id=proposal_id, run_id=run_id, conversation=conversation, user_id=user_id)
            )
            result = await resolve.execute(actor_user_id=user_id, proposal_id=proposal_id, decision='approve')
            stored = await proposals.get(proposal_id)
            decision = await proposals.get_decision(proposal_id)
            repeat = await resolve.execute(actor_user_id=user_id, proposal_id=proposal_id, decision='reject')
            assert stored is not None
            assert decision is not None
            return (
                stored.status.value,
                decision.decision,
                'approve' if result.applied else 'reject',
                repeat.resume_decisions[0]['type'] if repeat.resume_decisions else None,
            )
        finally:
            await pool.close()

    proposal_status, decision, applied, replay_decision = selector_run(_scenario())

    assert proposal_status == 'approved'
    assert decision == 'approve'
    assert applied == 'approve'
    assert replay_decision == 'approve'


def test_reject_records_terminal_decision_without_side_effect(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Reject терминален: предложение отклонено, повторное approve не меняет решение."""
    ns = run_namespace
    run_id = ns.run('uow-reject')
    conversation = ns.conversation('hitl-reject')
    user_id = ns.user('hitl-reject')
    proposal_id = f'{ns.name("prop")}-reject'

    async def _scenario() -> tuple[str, str, bool, str]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals, resolve = _open(pool, user_id=user_id)
            await proposals.create(
                _proposal(proposal_id=proposal_id, run_id=run_id, conversation=conversation, user_id=user_id)
            )
            result = await resolve.execute(actor_user_id=user_id, proposal_id=proposal_id, decision='reject')
            repeat = await resolve.execute(actor_user_id=user_id, proposal_id=proposal_id, decision='approve')
            stored = await proposals.get(proposal_id)
            decision = await proposals.get_decision(proposal_id)
            assert stored is not None
            assert decision is not None
            return stored.status.value, decision.decision, result.applied, repeat.decision.decision
        finally:
            await pool.close()

    proposal_status, decision, applied, replay_decision = selector_run(_scenario())

    assert proposal_status == 'rejected'
    assert decision == 'reject'
    assert applied is False
    assert replay_decision == 'reject'


def test_decision_rejected_when_run_is_not_awaiting(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Если run уже не ждёт HITL, решение не пишется."""
    ns = run_namespace
    run_id = ns.run('uow-completed')
    conversation = ns.conversation('hitl-uow')
    user_id = ns.user('hitl-uow')
    proposal_id = f'{ns.name("prop")}-completed'

    async def _scenario() -> tuple[str, bool]:
        await _seed_run(
            asyncpg_connect,
            run_id=run_id,
            conversation=conversation,
            user_id=user_id,
            status=RunStatus.COMPLETED,
        )
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals, resolve = _open(pool, user_id=user_id)
            await proposals.create(
                _proposal(proposal_id=proposal_id, run_id=run_id, conversation=conversation, user_id=user_id)
            )
            with pytest.raises(AlreadyResolvedError):
                await resolve.execute(actor_user_id=user_id, proposal_id=proposal_id, decision='approve')
            stored = await proposals.get(proposal_id)
            decision = await proposals.get_decision(proposal_id)
            assert stored is not None
            return stored.status.value, decision is None
        finally:
            await pool.close()

    proposal_status, no_decision = selector_run(_scenario())

    assert proposal_status == 'pending'
    assert no_decision is True


def test_expired_proposal_is_not_applied_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """TTL проверяется в момент решения: просроченное предложение остаётся pending."""
    ns = run_namespace
    run_id = ns.run('uow-expired')
    conversation = ns.conversation('hitl-expired')
    user_id = ns.user('hitl-expired')
    proposal_id = f'{ns.name("prop")}-expired'

    async def _scenario() -> tuple[bool, str]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals, resolve = _open(pool, user_id=user_id)
            await proposals.create(
                replace(
                    _proposal(
                        proposal_id=proposal_id,
                        run_id=run_id,
                        conversation=conversation,
                        user_id=user_id,
                    ),
                    created_at=_NOW - timedelta(hours=25),
                    updated_at=_NOW - timedelta(hours=25),
                )
            )
            rejected = False
            try:
                await resolve.execute(actor_user_id=user_id, proposal_id=proposal_id, decision='approve')
            except AlreadyResolvedError:
                rejected = True
            stored = await proposals.get(proposal_id)
            assert stored is not None
            return rejected, stored.status.value
        finally:
            await pool.close()

    rejected, proposal_status = selector_run(_scenario())

    assert rejected is True
    assert proposal_status == 'pending'


def test_concurrent_approve_and_reject_keep_one_winner_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Гонка approve/reject оставляет одно решение и согласованный статус."""
    ns = run_namespace
    run_id = ns.run('uow-race')
    conversation = ns.conversation('hitl-race')
    user_id = ns.user('hitl-race')
    proposal_id = f'{ns.name("prop")}-race'

    async def _scenario() -> tuple[bool, str, str]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=4)
        try:
            proposals, resolve = _open(pool, user_id=user_id)
            await proposals.create(
                _proposal(proposal_id=proposal_id, run_id=run_id, conversation=conversation, user_id=user_id)
            )
            barrier = asyncio.Barrier(2)

            async def _decide(decision: str) -> Any:
                await barrier.wait()
                return await resolve.execute(
                    actor_user_id=user_id,
                    proposal_id=proposal_id,
                    decision=decision,
                )

            results = await asyncio.gather(_decide('approve'), _decide('reject'), return_exceptions=True)
            no_errors = all(not isinstance(item, Exception) for item in results)
            decision = await proposals.get_decision(proposal_id)
            proposal = await proposals.get(proposal_id)
            assert decision is not None
            assert proposal is not None
            return no_errors, decision.decision, proposal.status.value
        finally:
            await pool.close()

    no_errors, decision, proposal_status = selector_run(_scenario())

    assert no_errors is True
    assert decision in {'approve', 'reject'}
    assert proposal_status == ('approved' if decision == 'approve' else 'rejected')


def test_batch_resume_decisions_follow_action_index_order(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Resume-решения выдаются только после решения всего batch'а и по `action_index`."""
    ns = run_namespace
    run_id = ns.run('uow-batch')
    conversation = ns.conversation('hitl-batch')
    user_id = ns.user('hitl-batch')
    first = f'{ns.name("prop")}-batch-0'
    second = f'{ns.name("prop")}-batch-1'

    async def _scenario() -> tuple[int, tuple[str, ...]]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals, resolve = _open(pool, user_id=user_id)
            await proposals.create(
                _proposal(
                    proposal_id=second,
                    run_id=run_id,
                    conversation=conversation,
                    user_id=user_id,
                    batch_id='batch-1',
                    action_index=1,
                )
            )
            await proposals.create(
                _proposal(
                    proposal_id=first,
                    run_id=run_id,
                    conversation=conversation,
                    user_id=user_id,
                    batch_id='batch-1',
                    action_index=0,
                )
            )
            partial = await resolve.execute(actor_user_id=user_id, proposal_id=second, decision='reject')
            final = await resolve.execute(actor_user_id=user_id, proposal_id=first, decision='approve')
            return len(partial.resume_decisions), tuple(item['type'] for item in final.resume_decisions)
        finally:
            await pool.close()

    partial_count, order = selector_run(_scenario())

    assert partial_count == 0
    assert order == ('approve', 'reject')


def test_opposite_decision_after_commit_returns_saved_decision(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Противоположное решение после commit возвращает сохранённое без повторного применения."""
    ns = run_namespace
    run_id = ns.run('uow-opposite')
    conversation = ns.conversation('hitl-opposite')
    user_id = ns.user('hitl-opposite')
    proposal_id = f'{ns.name("prop")}-opposite'

    async def _scenario() -> tuple[bool, str, str]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals, resolve = _open(pool, user_id=user_id)
            await proposals.create(
                _proposal(proposal_id=proposal_id, run_id=run_id, conversation=conversation, user_id=user_id)
            )
            await resolve.execute(actor_user_id=user_id, proposal_id=proposal_id, decision='approve')
            repeat = await resolve.execute(actor_user_id=user_id, proposal_id=proposal_id, decision='reject')
            decision = await proposals.get_decision(proposal_id)
            stored = await proposals.get(proposal_id)
            assert decision is not None
            assert stored is not None
            return repeat.applied, decision.decision, stored.status.value
        finally:
            await pool.close()

    repeat_applied, decision, proposal_status = selector_run(_scenario())

    assert repeat_applied is True
    assert decision == 'approve'
    assert proposal_status == 'approved'


def _coordinator(pool: Any) -> RunCoordinator:
    """Координатор поверх того же пула с фиксированными часами."""
    return RunCoordinator(
        runs=PostgresRunRepository(pool=pool),
        events=PostgresRunEventStore(pool=pool),
        clock=lambda: _NOW,
        lease_seconds=30.0,
        finalizer=PostgresRunFinalizer(pool=pool),
    )


async def _drain(stream: Any) -> None:
    """Прокрутить async-генератор продолжения: без этого тело не выполнится."""
    async for _ in stream:
        pass


class _FailingRequeueCoordinator:
    """Координатор, у которого падает постановка продолжения в очередь."""

    def __init__(self, record: Any) -> None:
        self._record = record

    async def get(self, run_id: str) -> Any:
        """Запуск уже прочитан сценарием решения."""
        del run_id
        return self._record

    async def requeue(self, run_id: str, *, decisions: Any) -> Any:
        """Сбой очереди: решение к этому моменту уже durable."""
        del run_id, decisions
        raise RuntimeError('queue down')


def test_requeue_after_decision_is_idempotent(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Продолжение ставится один раз: повтор не находит awaiting_decision, решения не дублируются."""
    ns = run_namespace
    run_id = ns.run('uow-requeue')
    conversation = ns.conversation('hitl-requeue')
    user_id = ns.user('hitl-requeue')
    proposal_id = f'{ns.name("prop")}-requeue'

    async def _scenario() -> tuple[bool, str, int, dict[str, Any] | None]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals, resolve = _open(pool, user_id=user_id)
            await proposals.create(
                _proposal(proposal_id=proposal_id, run_id=run_id, conversation=conversation, user_id=user_id)
            )
            result = await resolve.execute(actor_user_id=user_id, proposal_id=proposal_id, decision='approve')
            coordinator = _coordinator(pool)
            resume = ResumeRunUseCase(runs=coordinator)
            await _drain(
                resume.execute(
                    ResumeCommand(
                        actor_user_id=user_id,
                        run_id=run_id,
                        decisions=result.resume_decisions,
                    )
                )
            )
            with pytest.raises(BusyError):
                await _drain(
                    resume.execute(
                        ResumeCommand(
                            actor_user_id=user_id,
                            run_id=run_id,
                            decisions=result.resume_decisions,
                        )
                    )
                )
            stored = await coordinator.get(run_id)
            payload = stored.resume_payload if stored is not None else None
            pending = [item for item in await proposals.list_by_run(run_id=run_id) if item.status.value == 'pending']
            return (
                bool(result.resume_decisions),
                stored.status.value if stored is not None else 'missing',
                len(pending),
                payload,
            )
        finally:
            await pool.close()

    had_decisions, status, pending, payload = selector_run(_scenario())

    assert had_decisions is True
    assert status == 'accepted'
    assert pending == 0
    assert payload == {'decisions': [{'type': 'approve'}]}


def test_decision_survives_requeue_failure(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Сбой продолжения не откатывает решение: повтор POST безопасен."""
    ns = run_namespace
    run_id = ns.run('uow-requeue-fail')
    conversation = ns.conversation('hitl-requeue-fail')
    user_id = ns.user('hitl-requeue-fail')
    proposal_id = f'{ns.name("prop")}-requeue-fail'

    async def _scenario() -> tuple[str, str, str]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals, resolve = _open(pool, user_id=user_id)
            await proposals.create(
                _proposal(proposal_id=proposal_id, run_id=run_id, conversation=conversation, user_id=user_id)
            )
            result = await resolve.execute(actor_user_id=user_id, proposal_id=proposal_id, decision='approve')
            stored_run = await PostgresRunRepository(pool=pool).get(run_id)
            failing = ResumeRunUseCase(runs=_FailingRequeueCoordinator(stored_run))  # ty: ignore[invalid-argument-type]  # двойник читает get и падает на requeue
            with pytest.raises(RuntimeError):
                await _drain(
                    failing.execute(
                        ResumeCommand(
                            actor_user_id=user_id,
                            run_id=run_id,
                            decisions=result.resume_decisions,
                        )
                    )
                )
            decision = await proposals.get_decision(proposal_id)
            stored_proposal = await proposals.get(proposal_id)
            assert decision is not None
            assert stored_proposal is not None
            return decision.decision, stored_proposal.status.value, stored_proposal.proposal_id
        finally:
            await pool.close()

    decision, proposal_status, stored_proposal_id = selector_run(_scenario())

    assert decision == 'approve'
    assert proposal_status == 'approved'
    assert stored_proposal_id == proposal_id


def test_reject_comment_reaches_resume_plan_and_payload_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Причина отклонения сохраняется в ResumePlan и resume_payload без мутации данных."""
    ns = run_namespace
    run_id = ns.run('uow-reject-message')
    conversation = ns.conversation('hitl-reject-message')
    user_id = ns.user('hitl-reject-message')
    proposal_id = f'{ns.name("prop")}-reject-message'

    async def _scenario() -> tuple[bool, tuple[dict[str, str], ...], dict[str, Any] | None, str]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals, resolve = _open(pool, user_id=user_id)
            await proposals.create(
                replace(
                    _proposal(proposal_id=proposal_id, run_id=run_id, conversation=conversation, user_id=user_id),
                    batch_id=ns.name('batch'),
                )
            )
            result = await resolve.execute(
                actor_user_id=user_id,
                proposal_id=proposal_id,
                decision='reject',
                comment='Не подходит',
            )
            runs = PostgresRunRepository(pool=pool)
            plan = await GetRunResumePlanQuery(runs=runs, proposals=proposals).execute(
                run_id=run_id,
                actor_user_id=user_id,
            )
            assert plan is not None
            coordinator = _coordinator(pool)
            await _drain(
                ResumeRunUseCase(runs=coordinator).execute(
                    ResumeCommand(
                        actor_user_id=user_id,
                        run_id=run_id,
                        decisions=result.resume_decisions,
                    )
                )
            )
            stored = await coordinator.get(run_id)
            assert stored is not None
            return (
                result.resume_decisions == ({'type': 'reject', 'message': 'Не подходит'},),
                plan.decisions,
                stored.resume_payload,
                stored.status.value,
            )
        finally:
            await pool.close()

    decisions_match, plan_decisions, payload, status = selector_run(_scenario())

    assert decisions_match is True
    assert plan_decisions == ({'type': 'reject', 'message': 'Не подходит'},)
    assert payload == {'decisions': [{'type': 'reject', 'message': 'Не подходит'}]}
    assert status == 'accepted'


def test_edited_text_is_rejected_before_decision_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Пользовательская правка не принимается для платформенных предложений и не пишется в БД."""
    ns = run_namespace
    run_id = ns.run('uow-edited-reject')
    conversation = ns.conversation('hitl-edited-reject')
    user_id = ns.user('hitl-edited-reject')
    proposal_id = f'{ns.name("prop")}-edited-reject'

    async def _scenario() -> tuple[str, bool]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals, resolve = _open(pool, user_id=user_id)
            await proposals.create(
                _proposal(proposal_id=proposal_id, run_id=run_id, conversation=conversation, user_id=user_id)
            )
            reason = ''
            try:
                await resolve.execute(
                    actor_user_id=user_id,
                    proposal_id=proposal_id,
                    decision='approve',
                    edited_after_text='Текст правки',
                )
            except InvalidCommandError as exc:
                reason = str(exc.details.get('reason') or '')
            decision = await proposals.get_decision(proposal_id)
            return reason, decision is None
        finally:
            await pool.close()

    reason, no_decision = selector_run(_scenario())

    assert reason == 'edited_after_text_not_allowed'
    assert no_decision is True
