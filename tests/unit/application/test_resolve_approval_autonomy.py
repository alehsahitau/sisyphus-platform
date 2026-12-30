"""ResolveApprovalUseCase.execute_autonomy: политика P0, actor_kind и смешанный batch."""

from __future__ import annotations

import inspect
import itertools
import logging
from datetime import UTC, datetime, timedelta

import pytest
from tests.support.storage import (
    InMemoryProposalDecisionUnitOfWork,
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
    InMemoryWriteOperationJournal,
)

from src.application.approvals import resolve_approval
from src.application.approvals.dto import Proposal, ProposalStatus
from src.application.approvals.resolve_approval import ResolveApprovalUseCase
from src.application.errors import AlreadyResolvedError, ForbiddenError, InvalidCommandError
from src.application.events import RunStatus
from src.application.runs.coordinator import RunCoordinator

_USER = 'usr_1'
_USER_B = 'usr_2'
_RUN = 'run-1'
_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_MCP_READ = {'kind': 'mcp_tool', 'tool': 'mcp__srv__lookup', 'risk': 'read'}


class _Clock:
    def __init__(self, now: datetime = _NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _Stack:
    def __init__(self) -> None:
        self.clock = _Clock()
        self.proposals = InMemoryProposalRepository()
        self.journal = InMemoryWriteOperationJournal()
        self.runs = InMemoryRunRepository()
        self.events = InMemoryRunEventStore(runs=self.runs)
        self.coordinator = RunCoordinator(runs=self.runs, events=self.events, clock=self.clock)
        ids = itertools.count(1)
        self.resolve = ResolveApprovalUseCase(
            uow=InMemoryProposalDecisionUnitOfWork(
                runs=self.runs,
                proposals=self.proposals,
                journal=self.journal,
            ),
            clock=self.clock,
            id_factory=lambda: f'dec-{next(ids)}',
            approval_ttl=timedelta(hours=24),
        )

    async def ready(self) -> None:
        await self.coordinator.accept(
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id=_USER,
            agent_id='assistant',
            run_id=_RUN,
        )
        await self.runs.transition(run_id=_RUN, status=RunStatus.AWAITING_DECISION, now=self.clock.now)

    async def add_proposal(
        self,
        proposal_id: str = 'prop-1',
        *,
        section: str = 'mcp_tool',
        evidence: dict[str, object] | None = None,
        batch_id: str = 'batch-1',
        action_index: int = 0,
        user_id: str = _USER,
    ) -> Proposal:
        proposal = Proposal(
            proposal_id=proposal_id,
            run_id=_RUN,
            conversation_id='conv-1',
            user_id=user_id,
            profile_id=user_id,
            section=section,
            before_text='',
            after_text='lookup({})',
            rationale='Вызов внешнего инструмента',
            base_version=0,
            proposal_hash=f'hash-{proposal_id}',
            batch_id=batch_id,
            action_index=action_index,
            status=ProposalStatus.PENDING,
            created_at=self.clock.now,
            updated_at=self.clock.now,
            evidence=dict(_MCP_READ if evidence is None else evidence),
        )
        return await self.proposals.create(proposal)


async def _stack() -> _Stack:
    stack = _Stack()
    await stack.ready()
    return stack


async def test_autonomy_approves_mcp_tool_records_actor_kind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Автономное решение пишет actor_kind/mode/outcome и одобряет side effect."""
    caplog.set_level(logging.INFO)
    stack = await _stack()
    await stack.add_proposal(evidence=dict(_MCP_READ))

    result = await stack.resolve.execute_autonomy(
        actor_user_id=_USER,
        proposal_id='prop-1',
        mode='unattended',
    )

    assert result.decision.decision == 'approve'
    assert result.decision.actor_id == _USER
    assert result.decision.actor_kind == 'autonomy'
    assert result.decision.autonomy_mode == 'unattended'
    assert result.decision.autonomy_outcome == 'silent_execute'
    assert result.applied is True
    assert result.resume_decisions == ({'type': 'approve'},)
    stored_proposal = await stack.proposals.get('prop-1')
    assert stored_proposal is not None
    assert stored_proposal.status is ProposalStatus.APPROVED
    records = [r for r in caplog.records if r.__dict__.get('code') == 'autonomy_decision_recorded']
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.INFO
    assert record.__dict__['proposal_id'] == 'prop-1'
    assert record.__dict__['run_id'] == _RUN
    assert record.__dict__['mode'] == 'unattended'
    assert record.__dict__['priority'] == 'non_p0'
    assert record.__dict__['actor_kind'] == 'autonomy'


@pytest.mark.parametrize(
    ('section', 'evidence', 'expected_policy_reason'),
    [
        ('support_issue', {'kind': 'support_issue'}, 'support_issue'),
        (
            'mcp_tool',
            {'kind': 'mcp_tool', 'tool': 'mcp__srv__delete_item', 'risk': 'destructive'},
            'mcp_destructive',
        ),
        ('mcp_tool', {'kind': 'mcp_tool', 'tool': 'mcp__srv__lookup'}, 'mcp_unknown_risk'),
        ('execute', {'kind': 'execute'}, 'unknown_section'),
    ],
)
async def test_autonomy_refuses_p0_and_non_allowlisted_proposals(
    section: str,
    evidence: dict[str, object],
    expected_policy_reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P0/неизвестные виды отклоняются до записи решения; proposal не меняется."""
    caplog.set_level(logging.WARNING)
    stack = await _stack()
    await stack.add_proposal(section=section, evidence=evidence)

    with pytest.raises(InvalidCommandError) as raised:
        await stack.resolve.execute_autonomy(actor_user_id=_USER, proposal_id='prop-1', mode='unattended')

    assert raised.value.details['reason'] == 'autonomy_not_allowed'
    assert raised.value.details['policy_reason'] == expected_policy_reason
    assert await stack.proposals.get_decision('prop-1') is None
    stored_proposal = await stack.proposals.get('prop-1')
    assert stored_proposal is not None
    assert stored_proposal.status is ProposalStatus.PENDING
    warnings = [r for r in caplog.records if r.__dict__.get('code') is None and r.levelno == logging.WARNING]
    assert warnings


async def test_autonomy_refuses_mcp_destructive_tool() -> None:
    """MCP destructive всегда P0 даже в unattended."""
    stack = await _stack()
    await stack.add_proposal(
        section='mcp_tool',
        evidence={'kind': 'mcp_tool', 'tool': 'mcp__srv__delete_item', 'risk': 'destructive'},
    )

    with pytest.raises(InvalidCommandError) as raised:
        await stack.resolve.execute_autonomy(actor_user_id=_USER, proposal_id='prop-1', mode='unattended')

    assert raised.value.details['reason'] == 'autonomy_not_allowed'
    assert raised.value.details['policy_reason'] == 'mcp_destructive'
    assert await stack.proposals.get_decision('prop-1') is None


async def test_autonomy_bypass_guard_refuses_non_side_effect_proposal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Даже при обойдённой политике non-side-effect предложение не авто-одобряется."""
    stack = await _stack()
    await stack.add_proposal()
    monkeypatch.setattr(resolve_approval, 'is_side_effect_proposal', lambda _proposal: False)

    with pytest.raises(InvalidCommandError) as raised:
        await stack.resolve.execute_autonomy(actor_user_id=_USER, proposal_id='prop-1', mode='unattended')

    assert raised.value.details['reason'] == 'autonomy_not_allowed'
    assert await stack.proposals.get_decision('prop-1') is None


@pytest.mark.parametrize(
    ('mode', 'outcome'),
    [
        ('manual', 'silent_execute'),
        ('bogus', 'silent_execute'),
        ('high', 'ask_user'),
        ('unattended', 'approve'),
    ],
)
async def test_autonomy_rejects_invalid_mode_or_outcome(mode: str, outcome: str) -> None:
    """`manual`, неизвестный режим и иной исход отклоняются без записи решения."""
    stack = await _stack()
    await stack.add_proposal()

    with pytest.raises(InvalidCommandError) as raised:
        await stack.resolve.execute_autonomy(
            actor_user_id=_USER,
            proposal_id='prop-1',
            mode=mode,
            outcome=outcome,
        )

    assert raised.value.details['reason'] == 'autonomy_not_allowed'
    assert await stack.proposals.get_decision('prop-1') is None


async def test_autonomy_checks_owner() -> None:
    """Чужой actor не получает авто-решение и не меняет БД."""
    stack = await _stack()
    await stack.add_proposal()

    with pytest.raises(ForbiddenError):
        await stack.resolve.execute_autonomy(actor_user_id=_USER_B, proposal_id='prop-1', mode='unattended')

    assert await stack.proposals.get_decision('prop-1') is None
    stored_proposal = await stack.proposals.get('prop-1')
    assert stored_proposal is not None
    assert stored_proposal.status is ProposalStatus.PENDING


async def test_autonomy_requires_awaiting_decision_and_pending() -> None:
    """Решение вне `awaiting_decision` отклоняется без записи."""
    stack = await _stack()
    await stack.add_proposal()
    await stack.runs.transition(run_id=_RUN, status=RunStatus.RUNNING, now=stack.clock.now)

    with pytest.raises(AlreadyResolvedError):
        await stack.resolve.execute_autonomy(actor_user_id=_USER, proposal_id='prop-1', mode='unattended')

    assert await stack.proposals.get_decision('prop-1') is None


async def test_autonomy_is_idempotent_and_returns_existing_decision() -> None:
    """Повтор возвращает сохранённое решение; после пользовательского — не перезаписывает."""
    stack = await _stack()
    await stack.add_proposal('prop-auto', action_index=0)
    await stack.add_proposal('prop-user', action_index=1, batch_id='batch-2')

    first = await stack.resolve.execute_autonomy(actor_user_id=_USER, proposal_id='prop-auto', mode='unattended')
    second = await stack.resolve.execute_autonomy(actor_user_id=_USER, proposal_id='prop-auto', mode='unattended')
    assert second.decision == first.decision
    assert second.decision.actor_kind == 'autonomy'

    await stack.resolve.execute(actor_user_id=_USER, proposal_id='prop-user', decision='approve')
    existing_user = await stack.resolve.execute_autonomy(
        actor_user_id=_USER,
        proposal_id='prop-user',
        mode='unattended',
    )
    assert existing_user.decision.actor_kind == 'user'
    assert existing_user.decision.autonomy_mode is None
    assert existing_user.decision.autonomy_outcome is None


async def test_mixed_batch_human_resolution_returns_all_decisions_in_action_order() -> None:
    """Авто-решённый non-P0 и ручной P0 одного batch собираются в позиционном порядке."""
    stack = await _stack()
    await stack.add_proposal(
        'prop-tool',
        section='mcp_tool',
        evidence=dict(_MCP_READ),
        action_index=0,
    )
    await stack.add_proposal(
        'prop-support',
        section='support_issue',
        evidence={'kind': 'support_issue'},
        action_index=1,
    )

    auto_result = await stack.resolve.execute_autonomy(
        actor_user_id=_USER,
        proposal_id='prop-tool',
        mode='unattended',
    )
    assert auto_result.resume_decisions == ()

    human_result = await stack.resolve.execute(
        actor_user_id=_USER,
        proposal_id='prop-support',
        decision='reject',
        comment='Нужно обсудить',
    )
    assert human_result.resume_decisions == (
        {'type': 'approve'},
        {'type': 'reject', 'message': 'Нужно обсудить'},
    )
    tool_decision = await stack.proposals.get_decision('prop-tool')
    support_decision = await stack.proposals.get_decision('prop-support')
    assert tool_decision is not None
    assert support_decision is not None
    assert tool_decision.actor_kind == 'autonomy'
    assert support_decision.actor_kind == 'user'

    repeated_auto = await stack.resolve.execute_autonomy(
        actor_user_id=_USER,
        proposal_id='prop-tool',
        mode='unattended',
    )
    assert repeated_auto.resume_decisions == (
        {'type': 'approve'},
        {'type': 'reject', 'message': 'Нужно обсудить'},
    )
    with pytest.raises(InvalidCommandError):
        await stack.resolve.execute_autonomy(actor_user_id=_USER, proposal_id='prop-support', mode='unattended')


async def test_ui_execute_cannot_spoof_actor_kind() -> None:
    """Обычный execute не принимает actor_kind и пишет пользовательское решение."""
    assert 'actor_kind' not in inspect.signature(ResolveApprovalUseCase.execute).parameters
    assert 'actor_kind' not in inspect.signature(ResolveApprovalUseCase.execute_autonomy).parameters
    stack = await _stack()
    await stack.add_proposal()

    result = await stack.resolve.execute(
        actor_user_id=_USER,
        proposal_id='prop-1',
        decision='approve',
        comment='ок',
    )

    assert result.decision.actor_kind == 'user'
    assert result.decision.autonomy_mode is None
    assert result.decision.autonomy_outcome is None
    assert result.decision.comment == 'ок'


async def test_mcp_write_unattended_records_mode_and_approves_side_effect() -> None:
    """MCP write в unattended записывает режим и одобряет предложение."""
    stack = await _stack()
    await stack.add_proposal(
        section='mcp_tool',
        evidence={'kind': 'mcp_tool', 'tool': 'mcp__srv__update_item', 'risk': 'write'},
    )

    result = await stack.resolve.execute_autonomy(
        actor_user_id=_USER,
        proposal_id='prop-1',
        mode='unattended',
    )

    assert result.decision.actor_kind == 'autonomy'
    assert result.decision.autonomy_mode == 'unattended'
    assert result.decision.autonomy_outcome == 'silent_execute'
    assert result.applied is True
    assert result.status_message == 'chat.approval.receipt_tool_applied'
    stored_proposal = await stack.proposals.get('prop-1')
    assert stored_proposal is not None
    assert stored_proposal.status is ProposalStatus.APPROVED
