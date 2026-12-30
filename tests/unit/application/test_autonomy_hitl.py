"""AutonomyHitlService: авто-резолв не-P0, P0-защита, batch/requeue и идемпотентность."""

from __future__ import annotations

import itertools
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from tests.support.storage import (
    InMemoryProposalDecisionUnitOfWork,
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
    InMemoryWriteOperationJournal,
)
from tests.support.storage.autonomy_store import InMemoryUserAutonomySettingsRepository

from src.application.approvals.dto import Proposal, ProposalStatus
from src.application.approvals.resolve_approval import ResolveApprovalUseCase
from src.application.autonomy.dto import AutonomyDecision, AutonomyDecisionRequest, AutonomyHitlSummary
from src.application.autonomy.hitl import AutonomyHitlService
from src.application.errors import ApplicationError, ForbiddenError
from src.application.events import RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunRecord
from src.domain.autonomy import AutonomyMode, AutonomyOutcome, AutonomyPriority

_USER = 'usr_1'
_USER_B = 'usr_2'
_RUN = 'run-1'
_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_MCP_READ = {'kind': 'mcp_tool', 'tool': 'mcp__srv__lookup', 'risk': 'read'}
_MCP_WRITE = {'kind': 'mcp_tool', 'tool': 'mcp__srv__update_item', 'risk': 'write'}


class _Clock:
    """Управляемые часы для TTL и времени решений."""

    def __init__(self, now: datetime = _NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _Gate:
    """Детерминированный двойник гейта с записью запросов."""

    def __init__(
        self,
        *,
        default: AutonomyOutcome = AutonomyOutcome.SILENT_EXECUTE,
        reason: str = 'classifier_safe',
        outcomes: dict[str, AutonomyOutcome] | None = None,
    ) -> None:
        self.default = default
        self.reason = reason
        self.outcomes = outcomes or {}
        self.requests: list[AutonomyDecisionRequest] = []

    async def evaluate(self, request: AutonomyDecisionRequest) -> AutonomyDecision:
        self.requests.append(request)
        if request.mode is AutonomyMode.HIGH and request.proposal_kind == 'mcp_tool':
            outcome = AutonomyOutcome.ASK_USER
            reason = 'mode_not_allowed'
        else:
            outcome = self.outcomes.get(request.proposal_kind, self.default)
            reason = self.reason if outcome is AutonomyOutcome.SILENT_EXECUTE else 'low_confidence'
        return AutonomyDecision(outcome=outcome, priority=request.priority, reason=reason)


class _FailingResolve:
    """Двойник ResolveApprovalUseCase, падающий на записи решения."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls: list[str] = []

    async def execute_autonomy(self, *, actor_user_id: str, proposal_id: str, mode: Any) -> Any:
        del actor_user_id, mode
        self.calls.append(proposal_id)
        raise self.error


@dataclass
class _Stack:
    proposals: InMemoryProposalRepository
    runs: InMemoryRunRepository
    events: InMemoryRunEventStore
    coordinator: RunCoordinator
    journal: InMemoryWriteOperationJournal
    settings: InMemoryUserAutonomySettingsRepository
    resolve: Any
    clock: _Clock
    gate: _Gate | None = None
    service: AutonomyHitlService = field(init=False)

    def __post_init__(self) -> None:
        self.service = AutonomyHitlService(
            settings=self.settings,
            proposals=self.proposals,
            resolve=self.resolve,
            runs=self.coordinator,
            gate=self.gate,
        )

    async def add_proposal(  # noqa: PLR0913 - тестовая фабрика proposal
        self,
        *,
        proposal_id: str = 'prop-1',
        run_id: str = _RUN,
        user_id: str = _USER,
        section: str = 'mcp_tool',
        evidence: dict[str, object] | None = None,
        batch_id: str = 'batch-1',
        action_index: int = 0,
        rationale: str = 'Вызов внешнего инструмента',
        created_at: datetime | None = None,
    ) -> Proposal:
        if evidence is None:
            evidence = dict(_MCP_READ)
        proposal = Proposal(
            proposal_id=proposal_id,
            run_id=run_id,
            conversation_id='conv-1',
            user_id=user_id,
            profile_id=user_id,
            section=section,
            before_text='',
            after_text='lookup({})',
            rationale=rationale,
            base_version=0,
            proposal_hash=f'hash-{proposal_id}',
            batch_id=batch_id,
            action_index=action_index,
            status=ProposalStatus.PENDING,
            created_at=created_at or self.clock.now,
            updated_at=created_at or self.clock.now,
            evidence=dict(evidence or {}),
        )
        return await self.proposals.create(proposal)


_UNSET = object()


async def _stack(
    *,
    mode: AutonomyMode | None = AutonomyMode.UNATTENDED,
    gate: object = _UNSET,
    resolve_override: Any | None = None,
    run_status: RunStatus = RunStatus.AWAITING_DECISION,
) -> _Stack:
    clock = _Clock()
    proposals = InMemoryProposalRepository()
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    coordinator = RunCoordinator(runs=runs, events=events, clock=clock)
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id='assistant',
        run_id=_RUN,
    )
    if run_status is not RunStatus.ACCEPTED:
        await runs.transition(run_id=record.run_id, status=run_status, now=clock.now)
    journal = InMemoryWriteOperationJournal()
    ids = itertools.count(1)
    resolve = ResolveApprovalUseCase(
        uow=InMemoryProposalDecisionUnitOfWork(
            runs=runs,
            proposals=proposals,
            journal=journal,
        ),
        clock=clock,
        id_factory=lambda: f'dec-{next(ids)}',
        approval_ttl=timedelta(hours=24),
    )
    settings = InMemoryUserAutonomySettingsRepository()
    if mode is not None:
        await settings.set(_USER, mode, clock.now)
    resolved_gate: _Gate | None
    if gate is _UNSET:
        resolved_gate = _Gate()
    elif gate is None:
        resolved_gate = None
    else:
        resolved_gate = cast('_Gate', gate)
    return _Stack(
        proposals=proposals,
        runs=runs,
        events=events,
        coordinator=coordinator,
        journal=journal,
        settings=settings,
        resolve=resolve if resolve_override is None else resolve_override,
        clock=clock,
        gate=resolved_gate,
    )


async def _run_status(stack: _Stack) -> RunStatus:
    record = await stack.runs.get(_RUN)
    assert record is not None
    return record.status


async def _proposal_status(stack: _Stack, proposal_id: str) -> ProposalStatus:
    proposal = await stack.proposals.get(proposal_id)
    assert proposal is not None
    return proposal.status


async def _decision_actor_kind(stack: _Stack, proposal_id: str) -> str:
    decision = await stack.proposals.get_decision(proposal_id)
    assert decision is not None
    return decision.actor_kind


async def _record(stack: _Stack, *, user_id: str = _USER, status: RunStatus = RunStatus.AWAITING_DECISION) -> RunRecord:
    record = await stack.runs.get(_RUN)
    assert record is not None
    return RunRecord(
        run_id=record.run_id,
        conversation_id=record.conversation_id,
        thread_id=record.thread_id,
        user_id=user_id,
        agent_id=record.agent_id,
        status=status,
    )


async def test_disabled_gate_is_noop_without_reads() -> None:
    """Без собранного гейта сервис ничего не читает и не меняет."""
    stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=None)
    await stack.add_proposal()

    summary = await stack.service.resolve_after_pause(await _record(stack))

    assert summary == AutonomyHitlSummary()
    assert await stack.proposals.get_decision('prop-1') is None
    assert await _run_status(stack) is RunStatus.AWAITING_DECISION


async def test_manual_mode_is_noop_without_gate_calls() -> None:
    """`manual` оставляет все карточки человеку и не спрашивает гейт."""
    gate = _Gate()
    stack = await _stack(mode=AutonomyMode.MANUAL, gate=gate)
    await stack.add_proposal()

    summary = await stack.service.resolve_after_pause(await _record(stack))

    assert summary.mode == 'manual'
    assert summary.auto_approved == 0
    assert gate.requests == []
    assert await stack.proposals.get_decision('prop-1') is None


async def test_unattended_auto_resolves_mcp_read_and_write_and_requeues() -> None:
    """MCP read/write non-P0 в `unattended` разрешаются автономно; полный batch возвращается в очередь."""
    gate = _Gate()
    stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=gate)
    await stack.add_proposal(
        proposal_id='prop-read',
        section='mcp_tool',
        evidence=dict(_MCP_READ),
        action_index=0,
    )
    await stack.add_proposal(
        proposal_id='prop-write',
        section='mcp_tool',
        evidence=dict(_MCP_WRITE),
        action_index=1,
    )

    summary = await stack.service.resolve_after_pause(await _record(stack))

    assert summary.requeued is True
    assert summary.auto_approved == 2
    assert summary.pending == 0
    assert len(gate.requests) == 2
    assert {request.proposal_id for request in gate.requests} == {'prop-read', 'prop-write'}
    for request in gate.requests:
        assert request.mode is AutonomyMode.UNATTENDED
        assert request.priority is AutonomyPriority.NON_P0
        assert request.user_id == _USER
    read_decision = await stack.proposals.get_decision('prop-read')
    write_decision = await stack.proposals.get_decision('prop-write')
    assert read_decision is not None
    assert write_decision is not None
    for decision in (read_decision, write_decision):
        assert decision.decision == 'approve'
        assert decision.actor_kind == 'autonomy'
        assert decision.autonomy_mode == 'unattended'
        assert decision.autonomy_outcome == 'silent_execute'
    assert await _proposal_status(stack, 'prop-read') is ProposalStatus.APPROVED
    stored = await stack.runs.get(_RUN)
    assert stored is not None
    assert stored.status is RunStatus.ACCEPTED
    assert stored.resume_payload is not None
    assert stored.resume_payload['decisions'] == [{'type': 'approve'}, {'type': 'approve'}]
    assert stored.resume_count == 0


async def test_p0_actions_remain_pending_and_never_reach_gate() -> None:
    """Support, destructive MCP и неизвестные виды — P0: предложения остаются человеку, гейт не вызывается."""
    gate = _Gate()
    stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=gate)
    await stack.add_proposal(
        proposal_id='prop-unknown',
        section='execute',
        evidence={'kind': 'execute'},
        action_index=0,
    )
    await stack.add_proposal(
        proposal_id='prop-support',
        section='support_issue',
        evidence={'kind': 'support_issue'},
        action_index=1,
    )
    await stack.add_proposal(
        proposal_id='prop-mcp-delete',
        section='mcp_tool',
        evidence={'kind': 'mcp_tool', 'tool': 'mcp__srv__delete_item', 'risk': 'destructive'},
        action_index=2,
    )

    summary = await stack.service.resolve_after_pause(await _record(stack))

    assert summary.auto_approved == 0
    assert summary.pending == 3
    assert summary.requeued is False
    assert gate.requests == []
    for proposal_id in ('prop-unknown', 'prop-support', 'prop-mcp-delete'):
        assert await stack.proposals.get_decision(proposal_id) is None
        assert await _proposal_status(stack, proposal_id) is ProposalStatus.PENDING
    stored = await stack.runs.get(_RUN)
    assert stored is not None
    assert stored.status is RunStatus.AWAITING_DECISION


async def test_mixed_batch_partially_decided_no_requeue_and_human_gets_full_batch() -> None:
    """Смешанный batch: авто-решённый non-P0 + P0, ждём человека; его решение поднимает resume."""
    gate = _Gate()
    stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=gate)
    await stack.add_proposal(
        proposal_id='prop-tool',
        section='mcp_tool',
        evidence=dict(_MCP_READ),
        action_index=0,
    )
    await stack.add_proposal(
        proposal_id='prop-support',
        section='support_issue',
        evidence={'kind': 'support_issue'},
        action_index=1,
    )

    summary = await stack.service.resolve_after_pause(await _record(stack))

    assert summary.auto_approved == 1
    assert summary.pending == 1
    assert summary.requeued is False
    assert await stack.proposals.get_decision('prop-tool') is not None
    assert await stack.proposals.get_decision('prop-support') is None
    assert await _run_status(stack) is RunStatus.AWAITING_DECISION

    result = await stack.resolve.execute(
        actor_user_id=_USER,
        proposal_id='prop-support',
        decision='reject',
        comment='Не сейчас',
    )
    assert result.resume_decisions == ({'type': 'approve'}, {'type': 'reject', 'message': 'Не сейчас'})
    assert await _decision_actor_kind(stack, 'prop-tool') == 'autonomy'
    assert await _decision_actor_kind(stack, 'prop-support') == 'user'


async def test_mcp_write_requires_unattended_and_is_allowed_only_there() -> None:
    """MCP write в `high` получает `mode_not_allowed`; в `unattended` разрешается классификатором."""
    high_stack = await _stack(mode=AutonomyMode.HIGH, gate=_Gate())
    await high_stack.add_proposal(
        proposal_id='prop-mcp-high',
        section='mcp_tool',
        evidence=dict(_MCP_WRITE),
    )
    high_summary = await high_stack.service.resolve_after_pause(await _record(high_stack))
    assert high_summary.auto_approved == 0
    assert high_summary.pending == 1
    assert (await high_stack.proposals.get_decision('prop-mcp-high')) is None

    unattended_gate = _Gate()
    unattended_stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=unattended_gate)
    await unattended_stack.add_proposal(
        proposal_id='prop-mcp-unattended',
        section='mcp_tool',
        evidence=dict(_MCP_WRITE),
    )
    unattended_summary = await unattended_stack.service.resolve_after_pause(await _record(unattended_stack))
    assert unattended_summary.auto_approved == 1
    assert unattended_summary.requeued is True
    assert len(unattended_gate.requests) == 1
    assert unattended_gate.requests[0].mode is AutonomyMode.UNATTENDED
    assert unattended_gate.requests[0].risk == 'write'


async def test_classifier_ask_leaves_proposal_pending() -> None:
    """Отказ/low confidence гейта оставляет карточку человеку без записи решения."""
    gate = _Gate(default=AutonomyOutcome.ASK_USER)
    stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=gate)
    await stack.add_proposal()

    summary = await stack.service.resolve_after_pause(await _record(stack))

    assert summary.auto_approved == 0
    assert summary.pending == 1
    assert summary.requeued is False
    assert await stack.proposals.get_decision('prop-1') is None
    assert await _run_status(stack) is RunStatus.AWAITING_DECISION


async def test_resolve_failure_is_logged_warning_without_crash(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой записи авто-решения не роняет worker: WARNING и карточка остаётся."""
    caplog.set_level(logging.WARNING)
    failing = _FailingResolve(ForbiddenError('not owner'))
    stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=_Gate(), resolve_override=failing)
    await stack.add_proposal()

    summary = await stack.service.resolve_after_pause(await _record(stack))

    assert summary.auto_approved == 0
    assert summary.pending == 1
    assert failing.calls == ['prop-1']
    warnings = [record for record in caplog.records if record.__dict__.get('code') == 'autonomy_resolve_failed']
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].__dict__['error_type'] == 'ForbiddenError'
    assert warnings[0].__dict__['reason'] == 'forbidden'
    assert await stack.proposals.get_decision('prop-1') is None
    assert await _run_status(stack) is RunStatus.AWAITING_DECISION


async def test_already_decided_complete_batch_is_requeued_idempotently() -> None:
    """Повтор после сбоя requeue подхватывает полностью решённый batch без новых решений."""
    gate = _Gate()
    stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=gate)
    await stack.add_proposal()
    record = await _record(stack)
    # Эмуляция падения между записью решения и requeue: решение уже есть, run ждёт.
    await stack.resolve.execute_autonomy(actor_user_id=_USER, proposal_id='prop-1', mode=AutonomyMode.UNATTENDED)

    summary = await stack.service.resolve_after_pause(record)

    assert summary.auto_approved == 0
    assert summary.requeued is True
    assert gate.requests == []
    stored = await stack.runs.get(_RUN)
    assert stored is not None
    assert stored.status is RunStatus.ACCEPTED
    assert stored.resume_payload is not None
    assert stored.resume_payload['decisions'] == [{'type': 'approve'}]

    second = await stack.service.resolve_after_pause(await _record(stack, status=RunStatus.ACCEPTED))
    assert second.requeued is False
    assert gate.requests == []


async def test_requeue_only_when_run_still_awaiting_decision() -> None:
    """Если run уже не `awaiting_decision`, сервис не читает proposals и не трогает гейт."""
    gate = _Gate()
    stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=gate, run_status=RunStatus.RUNNING)
    await stack.add_proposal()

    summary = await stack.service.resolve_after_pause(await _record(stack, status=RunStatus.RUNNING))

    assert summary == AutonomyHitlSummary()
    assert gate.requests == []
    assert await stack.proposals.get_decision('prop-1') is None


async def test_multiple_batches_are_processed_separately_and_partial_blocks_requeue() -> None:
    """Старый batch с P0 остаётся pending, новый batch auto-решён: requeue не происходит."""
    stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=_Gate())
    await stack.add_proposal(
        proposal_id='prop-old-support',
        section='support_issue',
        evidence={'kind': 'support_issue'},
        batch_id='batch-old',
        action_index=0,
        created_at=_NOW - timedelta(minutes=5),
    )
    await stack.add_proposal(
        proposal_id='prop-new-tool',
        section='mcp_tool',
        evidence=dict(_MCP_READ),
        batch_id='batch-new',
        action_index=0,
        created_at=_NOW,
    )

    summary = await stack.service.resolve_after_pause(await _record(stack))

    assert summary.auto_approved == 1
    assert summary.pending == 1
    assert summary.requeued is False
    assert await stack.proposals.get_decision('prop-new-tool') is not None
    assert await stack.proposals.get_decision('prop-old-support') is None
    assert await _run_status(stack) is RunStatus.AWAITING_DECISION


async def test_proposal_of_other_owner_is_not_auto_approved() -> None:
    """Чужое по владельцу предложение в запуске не получает авто-решение."""
    stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=_Gate())
    await stack.add_proposal(proposal_id='prop-foreign', user_id=_USER_B)

    summary = await stack.service.resolve_after_pause(await _record(stack))

    assert summary.auto_approved == 0
    assert summary.pending == 1
    assert await stack.proposals.get_decision('prop-foreign') is None


def test_autonomy_application_error_has_code() -> None:
    """`ApplicationError.code` используется в WARNING-логе причины отказа."""
    error = ApplicationError('x', details={})
    assert isinstance(error.code, str)


@pytest.mark.parametrize(
    'evidence',
    [
        {'kind': 'mcp_tool', 'tool': 'mcp__crm__update_item'},
        {'kind': 'mcp_tool', 'tool': 'mcp__crm__update_item', 'risk': 'unknown'},
        {'kind': 'mcp_tool', 'tool': 'mcp__user_crm__manage_account', 'risk': 'destructive'},
    ],
)
async def test_mcp_missing_unknown_or_destructive_risk_never_passes_unattended(
    evidence: dict[str, object],
) -> None:
    """В `unattended` отсутствующий, `unknown` и `destructive` риск MCP остаются человеку без вызова гейта."""
    gate = _Gate()
    stack = await _stack(mode=AutonomyMode.UNATTENDED, gate=gate)
    await stack.add_proposal(proposal_id='prop-mcp-blocked', section='mcp_tool', evidence=evidence)

    summary = await stack.service.resolve_after_pause(await _record(stack))

    assert summary.auto_approved == 0
    assert summary.pending == 1
    assert summary.requeued is False
    assert gate.requests == []
    assert await stack.proposals.get_decision('prop-mcp-blocked') is None
