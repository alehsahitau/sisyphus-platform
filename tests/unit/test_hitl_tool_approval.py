"""HITL для внешних MCP-инструментов: карточка вызова и resume-решения."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from src.application.approvals.proposal_service import ProposalService
from src.application.approvals.resolve_approval import ResolveApprovalUseCase
from src.application.events import EventKind, RunStatus
from src.application.runs.coordinator import RunCoordinator
from tests.support.storage import (
    InMemoryProposalDecisionUnitOfWork,
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
    InMemoryWriteOperationJournal,
)

_USER = 'usr_tool'
_RUN = 'run-tool'


async def _stack() -> tuple[ResolveApprovalUseCase, ProposalService, InMemoryWriteOperationJournal, datetime]:
    """Стенд: run в awaiting_decision, tool-предложение и решение."""
    now = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
    proposals = InMemoryProposalRepository()
    journal = InMemoryWriteOperationJournal()
    runs = InMemoryRunRepository()
    coordinator = RunCoordinator(runs=runs, events=InMemoryRunEventStore(), clock=lambda: now)
    record = await coordinator.accept(
        conversation_id='conv-tool',
        thread_id='conv-tool',
        user_id=_USER,
        agent_id='assistant',
        run_id=_RUN,
    )
    await runs.transition(run_id=record.run_id, status=RunStatus.AWAITING_DECISION, now=now)
    service = ProposalService(
        proposals=proposals,
        clock=lambda: now,
        id_factory=lambda: 'prop-tool',
    )
    resolve = ResolveApprovalUseCase(
        uow=InMemoryProposalDecisionUnitOfWork(
            runs=runs,
            proposals=proposals,
            journal=journal,
        ),
        clock=lambda: now,
        id_factory=lambda: 'dec-tool',
        approval_ttl=timedelta(hours=24),
    )
    return resolve, service, journal, now


async def _propose(service: ProposalService) -> str:
    """Создать карточку подтверждения вызова MCP-инструмента."""
    proposal = await service.create_from_action(
        run_id=_RUN,
        conversation_id='conv-tool',
        user_id=_USER,
        action={
            'name': 'mcp__user_jobs__delete_job',
            'id': 'call-1',
            'args': {'job_id': 'job-42', 'reason': 'устарело'},
        },
    )
    assert proposal is not None
    return proposal.proposal_id


async def test_tool_proposal_holds_args_not_user_data_mutation() -> None:
    """Карточка внешнего инструмента хранит вызов и аргументы, а не правку данных."""
    _, service, _, _ = await _stack()
    proposal = await service.create_from_action(
        run_id=_RUN,
        conversation_id='conv-tool',
        user_id=_USER,
        action={'name': 'mcp__user_jobs__delete_job', 'id': 'call-1', 'args': {'job_id': 'job-42'}},
    )

    assert proposal is not None
    assert proposal.section == 'mcp_tool'
    assert proposal.evidence['kind'] == 'mcp_tool'
    assert proposal.evidence['tool'] == 'mcp__user_jobs__delete_job'
    assert 'job-42' in proposal.after_text
    assert proposal.before_text == ''
    assert proposal.base_version == 0


async def test_approve_tool_proposal_records_decision_and_defers_side_effect() -> None:
    """Approve фиксирует решение и разрешает side effect, но не исполняет его сам."""
    resolve, service, journal, _ = await _stack()
    proposal_id = await _propose(service)

    result = await resolve.execute(actor_user_id=_USER, proposal_id=proposal_id, decision='approve')

    assert result.applied is True
    assert result.resume_decisions == ({'type': 'approve'},)
    assert result.status_message == 'chat.approval.receipt_tool_applied'
    # Подтверждение не открывает write-операцию: внешний вызов исполняет граф
    # после resume, а не сценарий решения.
    assert journal._operations == {}


async def test_reject_tool_proposal_resumes_with_reject() -> None:
    """Reject возвращает графу позиционное решение `reject`."""
    resolve, service, journal, _ = await _stack()
    proposal_id = await _propose(service)

    result = await resolve.execute(actor_user_id=_USER, proposal_id=proposal_id, decision='reject')

    assert result.applied is False
    assert result.resume_decisions == ({'type': 'reject'},)
    assert journal._operations == {}


def test_partial_batch_fails_before_cards() -> None:
    """Если proposal'ов меньше, чем действий, batch отклоняется целиком (без мутаций)."""
    from src.infrastructure.agent_runtime.stream_helpers import _batch_failure_events  # noqa: PLC0415 - приватный хелпер

    events = _batch_failure_events(actions=2, proposals=1, agent_id='assistant', interrupts=1)

    assert len(events) == 1
    assert events[0].kind is EventKind.RUN_TERMINAL
    assert events[0].payload['status'] == RunStatus.FAILED.value
    assert events[0].payload['error']['code'] == 'proposal_partial'


def test_empty_batch_reports_unavailable_profile() -> None:
    """Ноль proposal'ов — отдельный код причины, а не общий internal."""
    from src.infrastructure.agent_runtime.stream_helpers import _batch_failure_events  # noqa: PLC0415 - приватный хелпер

    events = _batch_failure_events(actions=1, proposals=0, agent_id='assistant', interrupts=1)

    assert events[0].payload['error']['code'] == 'proposal_unavailable'
