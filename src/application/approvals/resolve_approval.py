"""Решение человека по HITL-предложению: approve/reject в одной транзакции.

Батчевый HITL: `Command(resume=...)` принимает решения позиционно, поэтому resume
данных выдаются только когда решены все предложения batch'а. Проверка владельца
и запись решения идут под lock'ом proposal+run, чтобы решение и состояние
запуска не разошлись. Подтверждение не мутирует пользовательские данные: оно
разрешает side effect (внешний вызов, обращение) при продолжении запуска.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.approvals.dto import (
    ApprovalResult,
    Decision,
    Proposal,
    ProposalStatus,
    decision_resume_payload,
)
from src.application.approvals.limits import MAX_DECISION_COMMENT_CHARS, MAX_PATCH_CHARS
from src.application.approvals.proposal_service import (
    SUPPORT_ISSUE_SECTION,
    is_side_effect_proposal,
    proposal_kind,
)
from src.application.autonomy.policy import autonomy_policy_for_proposal, is_autonomy_eligible
from src.application.errors import (
    AlreadyResolvedError,
    ApplicationError,
    ForbiddenError,
    InternalApplicationError,
    InvalidCommandError,
)
from src.application.events import RunStatus
from src.application.shared.time_limits import ONE_DAY_TTL
from src.domain.autonomy import AutonomyMode, AutonomyOutcome, parse_autonomy_mode

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.approvals.ports import (
        ProposalDecisionContext,
        ProposalDecisionUnitOfWorkPort,
        ProposalRepositoryPort,
    )
# Прикладной слой не импортирует infrastructure: namespace `src.*` подключён в setup_logging.
_log = logging.getLogger(__name__)


class ResolveApprovalUseCase:
    """Обработать решение человека по предложению (approve/reject) идемпотентно.

    Батчевый HITL: один interrupt может содержать несколько `action_requests`.
    `Command(resume=...)` принимает решения позиционно, поэтому resume запускается
    только когда решены **все** предложения batch'а, и решения идут в порядке
    `action_index`. До этого `resume_decisions` пуст, а UI ждёт остальные карточки.

    Вся проверка и запись идут в одной транзакции (`ProposalDecisionUnitOfWorkPort`):
    proposal и run читаются `FOR UPDATE`, поэтому approve/reject не гоняются.
    """

    def __init__(
        self,
        *,
        uow: ProposalDecisionUnitOfWorkPort,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
        approval_ttl: timedelta = ONE_DAY_TTL,
    ) -> None:
        """Собрать сценарий.

        Args:
            uow: Единица работы с lock'ом proposal+run и транзакционными портами.
            clock: Источник времени.
            id_factory: Генератор идентификаторов решений.
            approval_ttl: Срок жизни pending-предложения.
        """
        self._uow = uow
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: uuid4().hex)
        self._approval_ttl = approval_ttl

    async def execute(
        self,
        *,
        actor_user_id: str,
        proposal_id: str,
        decision: str,
        comment: str = '',
        edited_after_text: str = '',
    ) -> ApprovalResult:
        """Применить решение пользователя.

        Args:
            actor_user_id: Проверенный principal (не из payload).
            proposal_id: Предложение.
            decision: `approve` или `reject`.
            comment: Причина отклонения (для журнала решений).
            edited_after_text: Пользовательский текст правки; платформенные
                предложения не редактируются, поэтому непустое значение отклоняется.

        Returns:
            `ApprovalResult`; `resume_decisions` пуст, пока не решены все предложения batch'а.

        Побочные эффекты: в одной транзакции записывает решение по предложению;
        само действие выполняется при продолжении запуска после resume.

        Raises:
            InvalidCommandError: Некорректное решение или пользовательская правка
                недопустима для этого вида предложения.
            ForbiddenError: Решение принимает не владелец предложения.
            AlreadyResolvedError: Предложение уже решено/истекло, запуск не ждёт решения
                или сохранённый текст правки отличается от переданного.
        """
        if decision not in {'approve', 'reject'}:
            raise InvalidCommandError('Решение должно быть approve или reject.', details={'decision': decision})
        if len(comment) > MAX_DECISION_COMMENT_CHARS:
            raise InvalidCommandError(
                f'Комментарий длиннее {MAX_DECISION_COMMENT_CHARS} символов.',
                details={'reason': 'comment_too_long', 'limit': MAX_DECISION_COMMENT_CHARS},
            )
        edited = _normalize_edited_after_text(decision=decision, raw=edited_after_text)

        async with self._uow.begin(proposal_id=proposal_id) as context:
            return await self._resolve_locked(
                context,
                actor_user_id=actor_user_id,
                decision=decision,
                comment=comment,
                edited_after_text=edited,
            )

    async def execute_autonomy(
        self,
        *,
        actor_user_id: str,
        proposal_id: str,
        mode: str | AutonomyMode,
        outcome: str = AutonomyOutcome.SILENT_EXECUTE.value,
    ) -> ApprovalResult:
        """Записать автономное разрешение не-P0 side effect без участия человека.

        Внутренний путь для `AutonomyHitlService`; UI/HTTP его не вызывает.
        Владелец и детерминированная политика перепроверяются под lock'ом:
        P0, вид вне side-effect allowlist (`is_side_effect_proposal` false),
        неизвестный вид, `manual` или иной исход отклоняются до записи решения.
        Подтверждение только разрешает side effect и не мутирует данные.

        Args:
            actor_user_id: Владелец предложения (совпадает с `proposal.user_id`).
            proposal_id: Предложение HITL.
            mode: Режим `high` или `unattended`.
            outcome: Поддерживается только `silent_execute`.

        Returns:
            `ApprovalResult` с решением `approve`; `resume_decisions` заполняется,
            когда решены все предложения batch'а.

        Raises:
            InvalidCommandError: Недопустимый режим/исход или предложение не
                входит в явный non-P0 allowlist.
            ForbiddenError: Решение принимает не владелец предложения.
            AlreadyResolvedError: Предложение уже решено/истекло, запуск не ждёт решения.
        """
        try:
            resolved_mode = parse_autonomy_mode(mode)
        except ValueError as exc:
            raise InvalidCommandError(
                'Недопустимый режим автономии.',
                details={'reason': 'autonomy_not_allowed', 'mode': str(mode)},
            ) from exc
        if resolved_mode is AutonomyMode.MANUAL or outcome != AutonomyOutcome.SILENT_EXECUTE.value:
            raise InvalidCommandError(
                'Автономное решение недопустимо для этого режима или исхода.',
                details={'reason': 'autonomy_not_allowed', 'mode': resolved_mode.value, 'outcome': str(outcome)},
            )
        async with self._uow.begin(proposal_id=proposal_id) as context:
            return await self._resolve_autonomy_locked(
                context,
                actor_user_id=actor_user_id,
                mode=resolved_mode,
            )

    async def _resolve_autonomy_locked(
        self,
        context: ProposalDecisionContext,
        *,
        actor_user_id: str,
        mode: AutonomyMode,
    ) -> ApprovalResult:
        """Проверить политику/владельца и записать автономное approve под lock'ом."""
        proposal = context.proposal
        if proposal.user_id != actor_user_id:
            _log.warning(
                'автономное решение HITL отклонено: действует не владелец',
                extra={
                    'proposal_id': proposal.proposal_id,
                    'run_id': proposal.run_id,
                    'actor_user_id': actor_user_id,
                    'owner_user_id': proposal.user_id,
                },
            )
            raise ForbiddenError('Решение по предложению может принять только его владелец.')
        policy = autonomy_policy_for_proposal(
            proposal_kind=proposal_kind(proposal),
            section=proposal.section,
            evidence=proposal.evidence,
        )
        if not is_autonomy_eligible(policy) or not is_side_effect_proposal(proposal):
            _log.warning(
                'автономное решение HITL отклонено политикой P0',
                extra={
                    'proposal_id': proposal.proposal_id,
                    'run_id': proposal.run_id,
                    'mode': mode.value,
                    'priority': policy.priority.value,
                    'policy_reason': policy.reason,
                },
            )
            raise InvalidCommandError(
                'Автономное решение недопустимо для этого предложения.',
                details={
                    'reason': 'autonomy_not_allowed',
                    'priority': policy.priority.value,
                    'policy_reason': policy.reason,
                },
            )
        existing = await context.proposals.get_decision(proposal.proposal_id)
        if existing is not None:
            _log.debug(
                'автономное решение уже записано, возвращён сохранённый результат',
                extra={'proposal_id': proposal.proposal_id, 'decision': existing.decision},
            )
            return await self._existing_result(proposal, existing, context.proposals)
        self._require_pending(proposal)
        self._require_awaiting_decision(proposal, context.run_status)
        now = self._clock()
        self._require_not_expired(proposal, now)
        recorded = Decision(
            decision_id=f'dec_{self._id_factory()[:16]}',
            proposal_id=proposal.proposal_id,
            actor_id=actor_user_id,
            decision='approve',
            comment='',
            created_at=now,
            actor_kind='autonomy',
            autonomy_mode=mode.value,
            autonomy_outcome=AutonomyOutcome.SILENT_EXECUTE.value,
        )
        updated = await context.proposals.decide(decision=recorded, now=now)
        conflict = await self._concurrent_conflict(proposal, recorded, context.proposals)
        if conflict is not None:
            return conflict
        if updated is None:
            concurrent = await context.proposals.get_decision(proposal.proposal_id)
            if concurrent is not None:
                return await self._existing_result(proposal, concurrent, context.proposals)
            raise AlreadyResolvedError(
                'Предложение уже обработано.',
                details={'proposal_id': proposal.proposal_id},
            )
        _log.info(
            'автономное решение по предложению записано',
            extra={
                'code': 'autonomy_decision_recorded',
                'proposal_id': updated.proposal_id,
                'run_id': updated.run_id,
                'mode': mode.value,
                'priority': policy.priority.value,
                'outcome': AutonomyOutcome.SILENT_EXECUTE.value,
                'actor_kind': 'autonomy',
            },
        )
        resume_decisions = await self._batch_decisions(updated, context.proposals)
        status_message, status_params = _decision_status_message(updated, applied=True)
        return ApprovalResult(
            proposal=updated,
            decision=recorded,
            applied=True,
            status_message=status_message,
            resume_decisions=resume_decisions,
            status_params=status_params,
        )

    async def _resolve_locked(
        self,
        context: ProposalDecisionContext,
        *,
        actor_user_id: str,
        decision: str,
        comment: str,
        edited_after_text: str,
    ) -> ApprovalResult:
        """Выполнить решение внутри уже открытой транзакции."""
        proposal = context.proposal
        if proposal.user_id != actor_user_id:
            _log.warning(
                'решение HITL отклонено: действует не владелец',
                extra={
                    'proposal_id': proposal.proposal_id,
                    'run_id': proposal.run_id,
                    'actor_user_id': actor_user_id,
                    'owner_user_id': proposal.user_id,
                },
            )
            raise ForbiddenError('Решение по предложению может принять только его владелец.')

        existing = await context.proposals.get_decision(proposal.proposal_id)
        if existing is not None:
            _require_same_edited_text(existing, edited_after_text, proposal)
            _log.debug(
                'решение уже записано, возвращён сохранённый результат',
                extra={'proposal_id': proposal.proposal_id, 'decision': existing.decision},
            )
            return await self._existing_result(proposal, existing, context.proposals)

        if edited_after_text:
            raise InvalidCommandError(
                'Пользовательская правка недопустима для этого вида предложения.',
                details={'proposal_id': proposal.proposal_id, 'reason': 'edited_after_text_not_allowed'},
            )

        self._require_pending(proposal)
        self._require_awaiting_decision(proposal, context.run_status)
        now = self._clock()
        self._require_not_expired(proposal, now)

        recorded = Decision(
            decision_id=f'dec_{self._id_factory()[:16]}',
            proposal_id=proposal.proposal_id,
            actor_id=actor_user_id,
            decision='approve' if decision == 'approve' else 'reject',
            comment=comment,
            edited_after_text=edited_after_text,
            created_at=now,
            actor_kind='user',
        )
        updated = await context.proposals.decide(decision=recorded, now=now)
        conflict = await self._concurrent_conflict(proposal, recorded, context.proposals)
        if conflict is not None:
            return conflict
        if updated is None:
            # Конкурентное решение: если оно совпадает — идемпотентный ответ, иначе конфликт.
            concurrent = await context.proposals.get_decision(proposal.proposal_id)
            if concurrent is not None:
                _require_same_edited_text(concurrent, recorded.edited_after_text, proposal)
                return await self._existing_result(proposal, concurrent, context.proposals)
            raise AlreadyResolvedError(
                'Предложение уже обработано.',
                details={'proposal_id': proposal.proposal_id},
            )

        applied = decision == 'approve'
        _log.info(
            'решение по предложению записано',
            extra={
                'proposal_id': updated.proposal_id,
                'run_id': updated.run_id,
                'decision': recorded.decision,
                'section': updated.section,
                'applied': applied,
                'edited_by_user': bool(recorded.edited_after_text),
            },
        )
        resume_decisions = await self._batch_decisions(updated, context.proposals)
        status_message, status_params = _decision_status_message(updated, applied=applied)
        return ApprovalResult(
            proposal=updated,
            decision=recorded,
            applied=applied,
            status_message=status_message,
            resume_decisions=resume_decisions,
            status_params=status_params,
        )

    @staticmethod
    def _require_pending(proposal: Proposal) -> None:
        """Отказать в решении по истёкшему или уже вытесненному предложению."""
        if proposal.status is ProposalStatus.PENDING:
            return
        # Истёкшее предложение нельзя подтверждать: side effect выполнялся бы без
        # действующего права пользователя на это решение (TTL/терминальный run
        # уже закрыли карточку).
        raise AlreadyResolvedError(
            'Предложение больше не ожидает решения.',
            details={'proposal_id': proposal.proposal_id, 'status': proposal.status.value},
        )

    @staticmethod
    def _require_awaiting_decision(proposal: Proposal, run_status: RunStatus | None) -> None:
        """Решение принимается только пока запуск ждёт HITL."""
        if run_status is RunStatus.AWAITING_DECISION:
            return
        raise AlreadyResolvedError(
            'Запуск больше не ожидает решения.',
            details={
                'proposal_id': proposal.proposal_id,
                'run_id': proposal.run_id,
                'run_status': run_status.value if run_status is not None else None,
            },
        )

    def _require_not_expired(self, proposal: Proposal, now: datetime) -> None:
        """Отказать, если предложение старше TTL (даже если TTL-политика ещё не сработала)."""
        created_at = proposal.created_at or now
        if now - created_at <= self._approval_ttl:
            return
        raise AlreadyResolvedError(
            'Срок подтверждения истёк. Повторите запрос.',
            details={'proposal_id': proposal.proposal_id},
        )

    async def _concurrent_conflict(
        self,
        proposal: Proposal,
        recorded: Decision,
        proposals: ProposalRepositoryPort,
    ) -> ApprovalResult | None:
        """Вернуть ответ по чужому решению, если конкурентный клик успел первым."""
        stored = await proposals.get_decision(proposal.proposal_id)
        if stored is None or stored.decision_id == recorded.decision_id:
            return None
        _require_same_edited_text(stored, recorded.edited_after_text, proposal)
        updated = await proposals.get(proposal.proposal_id) or proposal
        return await self._existing_result(updated, stored, proposals)

    async def _batch_decisions(
        self,
        proposal: Proposal,
        proposals: ProposalRepositoryPort,
    ) -> tuple[dict[str, str], ...]:
        """Собрать решения batch'а в порядке `action_index`; пусто, если решены не все."""
        # Предложения с пустым batch_id (до миграции batch) не склеиваются в один batch.
        batch = (
            (proposal,)
            if proposal.batch_id == ''
            else await proposals.list_by_batch(run_id=proposal.run_id, batch_id=proposal.batch_id)
        )
        decisions: list[dict[str, str]] = []
        stored = await proposals.get_decisions([item.proposal_id for item in batch])
        for item in batch:
            decision = stored.get(item.proposal_id)
            if decision is None:
                return ()
            decisions.append(decision_resume_payload(decision))
        return tuple(decisions)

    async def _existing_result(
        self,
        proposal: Proposal,
        decision: Decision,
        proposals: ProposalRepositoryPort,
    ) -> ApprovalResult:
        """Идемпотентный ответ для уже принятого решения."""
        applied = decision.decision == 'approve' and proposal.status is ProposalStatus.APPROVED
        resume_decisions = await self._batch_decisions(proposal, proposals)
        status_message = _existing_status_message(proposal, applied=applied)
        return ApprovalResult(
            proposal=proposal,
            decision=decision,
            applied=applied,
            status_message=status_message,
            resume_decisions=resume_decisions,
            status_params={},
        )


def _normalize_edited_after_text(*, decision: str, raw: object) -> str:
    """Проверить пользовательский текст правки до входа в транзакцию."""
    if raw is None:
        return ''
    if not isinstance(raw, str):
        raise InvalidCommandError(
            'Поле edited_after_text должно быть строкой.',
            details={'reason': 'invalid_field', 'field': 'edited_after_text'},
        )
    if raw == '':
        return ''
    if decision != 'approve':
        raise InvalidCommandError(
            'Пользовательская правка допустима только при подтверждении.',
            details={'reason': 'edited_after_text_not_allowed', 'field': 'edited_after_text'},
        )
    value = raw.strip()
    if not value:
        raise InvalidCommandError(
            'Текст правки не может быть пустым.',
            details={'reason': 'edited_after_text_empty', 'field': 'edited_after_text'},
        )
    if len(value) > MAX_PATCH_CHARS:
        raise InvalidCommandError(
            f'Текст правки длиннее {MAX_PATCH_CHARS} символов.',
            details={'reason': 'edited_after_text_too_long', 'limit': MAX_PATCH_CHARS},
        )
    return value


def _require_same_edited_text(existing: Decision, edited_after_text: str, proposal: Proposal) -> None:
    """Повтор решения идемпотентен только для того же пользовательского текста."""
    if existing.edited_after_text != edited_after_text:
        _log.warning(
            'решение HITL отклонено: текст правки отличается от сохранённого',
            extra={
                'proposal_id': proposal.proposal_id,
                'run_id': proposal.run_id,
                'reason': 'edited_after_text_mismatch',
            },
        )
        raise AlreadyResolvedError(
            'Предложение уже решено с другим текстом правки.',
            details={'proposal_id': proposal.proposal_id, 'reason': 'edited_after_text_mismatch'},
        )


def _decision_status_message(proposal: Proposal, *, applied: bool) -> tuple[str, dict[str, str]]:
    """Ключ и параметры квитанции решения: зависит от вида предложения, а не только от решения."""
    kind = proposal_kind(proposal)
    if kind == SUPPORT_ISSUE_SECTION:
        key = 'chat.approval.receipt_support_applied' if applied else 'chat.approval.receipt_support_rejected'
        return key, {}
    key = 'chat.approval.receipt_tool_applied' if applied else 'chat.approval.receipt_tool_rejected'
    return key, {}


def _existing_status_message(proposal: Proposal, *, applied: bool) -> str:
    """Ключ идемпотентного сообщения для уже принятого решения."""
    kind = proposal_kind(proposal)
    if kind == SUPPORT_ISSUE_SECTION:
        return (
            'chat.approval.receipt_existing_support_applied'
            if applied
            else 'chat.approval.receipt_existing_support_rejected'
        )
    return 'chat.approval.receipt_existing_tool_applied' if applied else 'chat.approval.receipt_existing_tool_rejected'


#: Код envelope операции → типизированная ошибка прикладного слоя. Неизвестный
#: код — `internal`, а не ошибка ввода: незапланированный исход нельзя выдавать
#: за 422 и подсказывать пользователю «исправьте ввод».
_ERROR_BY_CODE: dict[str, type[ApplicationError]] = {
    'forbidden': ForbiddenError,
    'invalid_argument': InvalidCommandError,
    'internal': InternalApplicationError,
}


def code_for(source: Exception | str, *, message: str, proposal_id: str) -> ApplicationError:
    """Перевести исключение действия или код envelope в типизированную ошибку.

    Args:
        source: Исключение из write-операции либо `error_code` её envelope.
        message: Безопасный текст для пользователя.
        proposal_id: Предложение, к которому относится решение (без PII).

    Returns:
        Типизированная `ApplicationError`.
    """
    details = {'proposal_id': proposal_id}
    if isinstance(source, str):
        error_type = _ERROR_BY_CODE.get(source, InternalApplicationError)
        if error_type is InternalApplicationError:
            message = 'Внутренняя ошибка при обработке решения. Повторите попытку.'
        return error_type(message, details=details)
    if isinstance(source, ApplicationError):
        return source
    if isinstance(source, ValueError):
        return InvalidCommandError(message, details=details)
    return InternalApplicationError('Внутренняя ошибка при обработке решения. Повторите попытку.', details=details)


__all__ = ['ResolveApprovalUseCase', 'code_for']
