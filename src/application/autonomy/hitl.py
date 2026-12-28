"""Авто-резолв не-P0 предложений HITL после фиксации паузы запуска.

Сервис вызывается worker'ом после того, как `awaiting_decision` зафиксирован
одной транзакцией с `run.terminal`. Он читает режим владельца, для каждого
pending-предложения применяет детерминированную политику P0/allowlist и только
для явного non-P0 спрашивает гейт. `silent_execute` записывает решение через
`ResolveApprovalUseCase.execute_autonomy` (подтверждение только разрешает side
effect и не мутирует пользовательские данные). Запуск возвращается в очередь
только когда последний batch полностью решён; частичный batch остаётся
человеку. Повторный вызов безопасен: решённые предложения и завершённые паузы
пропускаются.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.approvals.dto import ProposalStatus, decision_resume_payload
from src.application.approvals.proposal_service import proposal_kind
from src.application.autonomy.dto import (
    AutonomyDecision,
    AutonomyDecisionRequest,
    AutonomyHitlSummary,
)
from src.application.autonomy.policy import (
    AutonomyPolicyDecision,
    autonomy_policy_for_proposal,
    is_autonomy_eligible,
)
from src.application.errors import ApplicationError
from src.application.events import RunStatus
from src.domain.autonomy import AutonomyMode, AutonomyOutcome, AutonomyPriority

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.application.approvals.dto import Proposal
    from src.application.approvals.ports import ProposalRepositoryPort
    from src.application.approvals.resolve_approval import ResolveApprovalUseCase
    from src.application.autonomy.ports import AutonomyGatePort, UserAutonomySettingsRepositoryPort
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord

__all__ = ['AutonomyHitlService']

_log = logging.getLogger(__name__)

_MIN_TIME = datetime.min.replace(tzinfo=UTC)


class AutonomyHitlService:
    """Оркестратор авто-резолва не-P0 HITL после паузы запуска."""

    def __init__(
        self,
        *,
        settings: UserAutonomySettingsRepositoryPort,
        proposals: ProposalRepositoryPort,
        resolve: ResolveApprovalUseCase,
        runs: RunCoordinator,
        gate: AutonomyGatePort | None = None,
    ) -> None:
        """Собрать сервис; `gate=None` — фича выключена и проход ничего не читает."""
        self._settings = settings
        self._proposals = proposals
        self._resolve = resolve
        self._runs = runs
        self._gate = gate

    async def resolve_after_pause(self, record: RunRecord) -> AutonomyHitlSummary:
        """Обработать паузу `awaiting_decision` и при полном batch поставить resume.

        Побочные эффекты: записывает автономные решения approve (без мутации
        пользовательских данных) через `ResolveApprovalUseCase`; при полностью
        решённом последнем batch'е вызывает `RunCoordinator.requeue`. Любой сбой
        гейта или записи решения оставляет предложение человеку и не роняет worker.
        """
        if self._gate is None:
            return AutonomyHitlSummary()
        run = await self._runs.get(record.run_id)
        if run is None or run.status is not RunStatus.AWAITING_DECISION:
            return AutonomyHitlSummary()
        mode = await self._settings.get(run.user_id) or AutonomyMode.MANUAL
        if mode is AutonomyMode.MANUAL:
            return AutonomyHitlSummary(mode=mode.value)
        proposals = await self._proposals.list_by_run(run_id=run.run_id)
        if not proposals:
            return AutonomyHitlSummary(mode=mode.value)

        pending = [item for item in proposals if item.status is ProposalStatus.PENDING]
        processed = 0
        auto_approved = 0
        decisions: list[AutonomyDecision] = []
        for proposal in pending:
            processed += 1
            policy = _policy(proposal)
            request = _request_for(run=run, proposal=proposal, mode=mode, policy=policy)
            if not is_autonomy_eligible(policy) or policy.priority is AutonomyPriority.P0:
                decision = AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=AutonomyPriority.P0,
                    reason='p0_hard_hitl',
                )
                decisions.append(decision)
                _log_p0_left_to_user(run=run, proposal_id=proposal.proposal_id, mode=mode)
                continue
            decision = await self._gate.evaluate(request)
            decisions.append(decision)
            if decision.outcome is not AutonomyOutcome.SILENT_EXECUTE:
                continue
            if await self._execute_auto(run=run, proposal_id=proposal.proposal_id, mode=mode):
                auto_approved += 1

        fresh = await self._proposals.list_by_run(run_id=run.run_id)
        pending_left = [item for item in fresh if item.status is ProposalStatus.PENDING]
        if pending_left:
            _log.info(
                'автономия: часть решений остаётся пользователю',
                extra={
                    'code': 'autonomy_partial',
                    'run_id': run.run_id,
                    'auto': auto_approved,
                    'pending': len(pending_left),
                },
            )
            return AutonomyHitlSummary(
                mode=mode.value,
                processed=processed,
                auto_approved=auto_approved,
                pending=len(pending_left),
                requeued=False,
                details=tuple(decisions),
            )

        requeued = await self._requeue_if_complete(run=run, proposals=fresh)
        return AutonomyHitlSummary(
            mode=mode.value,
            processed=processed,
            auto_approved=auto_approved,
            pending=0,
            requeued=requeued,
            details=tuple(decisions),
        )

    async def _execute_auto(self, *, run: RunRecord, proposal_id: str, mode: AutonomyMode) -> bool:
        """Записать автономное approve; ошибка остаётся предупреждением без падения."""
        try:
            result = await self._resolve.execute_autonomy(
                actor_user_id=run.user_id,
                proposal_id=proposal_id,
                mode=mode,
            )
        except Exception as exc:  # noqa: BLE001 - сбой авто-решения не роняет worker
            reason = exc.code if isinstance(exc, ApplicationError) else 'unexpected'
            _log.warning(
                'автономное решение не записано',
                extra={
                    'code': 'autonomy_resolve_failed',
                    'run_id': run.run_id,
                    'proposal_id': proposal_id,
                    'error_type': type(exc).__name__,
                    'reason': reason,
                },
            )
            return False
        # Гонка с пользовательским решением: чужое решение не считается авто-одобрением.
        return bool(result.decision.actor_kind == 'autonomy')

    async def _requeue_if_complete(self, *, run: RunRecord, proposals: tuple[Proposal, ...]) -> bool:
        """Поставить запуск в очередь, если последний batch полностью решён."""
        groups = _batch_groups(proposals)
        if not groups:
            return False
        latest = sorted(
            groups[-1], key=lambda item: (item.action_index, item.created_at or _MIN_TIME, item.proposal_id)
        )
        stored = await self._proposals.get_decisions([item.proposal_id for item in latest])
        decisions: list[dict[str, str]] = []
        for item in latest:
            decision = stored.get(item.proposal_id)
            if decision is None:
                return False
            decisions.append(decision_resume_payload(decision))
        current = await self._runs.get(run.run_id)
        if current is None or current.status is not RunStatus.AWAITING_DECISION:
            return False
        try:
            await self._runs.requeue(run.run_id, decisions=decisions)
        except ApplicationError as exc:
            _log.warning(
                'автономия: запуск не поставлен в очередь',
                extra={
                    'code': 'autonomy_requeue_skipped',
                    'run_id': run.run_id,
                    'error_type': type(exc).__name__,
                    'reason': exc.code,
                },
            )
            return False
        _log.info(
            'автономия: запуск поставлен в очередь',
            extra={
                'code': 'autonomy_requeued',
                'run_id': run.run_id,
                'count': len(decisions),
            },
        )
        return True


def _policy(proposal: Proposal) -> AutonomyPolicyDecision:
    """Классифицировать proposal детерминированной политикой."""
    return autonomy_policy_for_proposal(
        proposal_kind=proposal_kind(proposal),
        section=proposal.section,
        evidence=proposal.evidence,
    )


def _request_for(
    *,
    run: RunRecord,
    proposal: Proposal,
    mode: AutonomyMode,
    policy: AutonomyPolicyDecision,
) -> AutonomyDecisionRequest:
    """Собрать безопасные метаданные запроса к гейту без контента."""
    fields: Mapping[str, object] = proposal.evidence or {}
    tool_name = str(fields.get('tool') or '')
    return AutonomyDecisionRequest(
        run_id=run.run_id,
        user_id=run.user_id,
        proposal_id=proposal.proposal_id,
        mode=mode,
        proposal_kind=policy.kind,
        section=proposal.section,
        tool_name=tool_name,
        risk=policy.risk,
        priority=policy.priority,
        rationale=proposal.rationale,
    )


def _batch_groups(proposals: tuple[Proposal, ...]) -> list[list[Proposal]]:
    """Сгруппировать предложения по batch'ам, сохраняя порядок появления."""
    groups: dict[str, list[Proposal]] = {}
    order: list[str] = []
    for proposal in proposals:
        key = proposal.batch_id or f'__single__:{proposal.proposal_id}'
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(proposal)
    return [groups[key] for key in order]


def _log_p0_left_to_user(*, run: RunRecord, proposal_id: str, mode: AutonomyMode) -> None:
    """Записать структурное событие пропуска P0 без вызова классификатора."""
    _log.info(
        'автономия: P0 оставлен пользователю',
        extra={
            'code': 'autonomy_decision',
            'run_id': run.run_id,
            'proposal_id': proposal_id,
            'mode': mode.value,
            'outcome': AutonomyOutcome.ASK_USER.value,
            'priority': AutonomyPriority.P0.value,
            'reason': 'p0_hard_hitl',
            'risk_score': None,
            'backend': '',
            'duration_ms': 0.0,
            'error_type': None,
        },
    )
