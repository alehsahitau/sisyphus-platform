"""SmartSteerTriage: предложение отдельной ветки вместо автозапуска.

Сценарии триажа сообщений активного запуска:
    * классификатор решает, дополнение это или отдельная тема;
    * при любом сбое, выключенном флаге, лимите и неуверенности сообщение
      уходит в прежнюю durable-очередь (`ADDITIVE_HINT`);
    * `SIDE_BRANCH` только создаёт pending-предложение; ветка открывается
      исключительно явным решением владельца через `ResolveSteerProposalUseCase`.

Порты и DTO живут здесь, реализация классификатора и хранилища — в
`infrastructure`; владелец всегда приходит из проверенного principal.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable
from uuid import NAMESPACE_URL, uuid4, uuid5

from src.application.errors import (
    ForbiddenError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
)
from src.application.runs.queue import (
    MAX_QUEUED_MESSAGE_CHARS,
    QUEUEABLE_RUN_STATUSES,
    EnqueueRunMessageCommand,
    EnqueueRunMessageUseCase,
    queued_message_fingerprint,
)
from src.application.shared.dto import SubmitTurnCommand
from src.domain.steer_triage import (
    SteerBranchProposal,
    SteerBranchProposalStatus,
    SteerTriageClassification,
    SteerTriageOutcome,
    steer_content_fingerprint,
    steer_proposal_preview,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.runs.dto import QueuedRunMessage, RunRecord
    from src.application.runs.ports import RunMessageQueuePort, RunRepositoryPort
    from src.application.runs.turn import AcceptTurnUseCase

#: Прикладной слой не импортирует `src.infrastructure`: namespace `src.*`
#: подключается к обработчику логов и фильтру масок при настройке логирования.
_log = logging.getLogger(__name__)

__all__ = [
    'DEFAULT_MAX_SIDE_BRANCH_PER_RUN',
    'ListSteerProposalsQuery',
    'ResolveSteerProposalAction',
    'ResolveSteerProposalCommand',
    'ResolveSteerProposalResult',
    'ResolveSteerProposalUseCase',
    'SteerBranchProposalView',
    'SteerMessageResult',
    'SteerProposalRepositoryPort',
    'SteerTriageClassifierPort',
    'TriageActiveRunMessageUseCase',
    'branch_conversation_id',
]

#: Дефолтный лимит pending-предложений на запуск (совпадает с дефолтом конфига).
DEFAULT_MAX_SIDE_BRANCH_PER_RUN = 3

#: Предел страницы pending-предложений для карточки чата.
_LIST_LIMIT = 10


@runtime_checkable
class SteerTriageClassifierPort(Protocol):
    """Оценка сообщения активного запуска: дополнение либо отдельная ветка."""

    async def classify(
        self,
        *,
        run_id: str,
        active_prompt: str,
        message: str,
    ) -> SteerTriageClassification:
        """Вернуть безопасное решение триажа без текста сообщения."""
        ...


@runtime_checkable
class SteerProposalRepositoryPort(Protocol):
    """Owner-scoped хранилище предложений отдельной ветки."""

    async def create_pending(
        self,
        proposal: SteerBranchProposal,
        *,
        pending_limit: int,
    ) -> tuple[SteerBranchProposal, bool]:
        """Идемпотентно создать pending-предложение с проверкой лимита на запуск.

        Raises:
            IdempotencyConflictError: Тот же ключ связан с другим текстом.
            InvalidCommandError: Лимит pending-предложений запуска исчерпан.
        """
        ...

    async def get_for_user(self, *, user_id: str, proposal_id: str) -> SteerBranchProposal | None:
        """Вернуть предложение владельца; чужое неотличимо от отсутствующего."""
        ...

    async def find_by_idempotency(
        self,
        *,
        user_id: str,
        run_id: str,
        idempotency_key: str,
    ) -> SteerBranchProposal | None:
        """Найти предложение владельца по `(run_id, idempotency_key)`."""
        ...

    async def list_pending_for_active_run(
        self,
        *,
        user_id: str,
        conversation_id: str,
        run_id: str,
        limit: int = _LIST_LIMIT,
    ) -> tuple[SteerBranchProposal, ...]:
        """Вернуть pending-предложения только у активного (`running`/`awaiting_decision`) запуска."""
        ...

    async def count_pending(self, *, user_id: str, run_id: str) -> int:
        """Сколько pending-предложений у запуска владельца."""
        ...

    async def transition_pending(
        self,
        *,
        user_id: str,
        proposal_id: str,
        new_status: SteerBranchProposalStatus,
        now: datetime,
        resolved_conversation_id: str | None = None,
        resolved_run_id: str | None = None,
        resolved_message_id: str | None = None,
    ) -> SteerBranchProposal | None:
        """CAS `pending -> new_status`, очищающий исходный текст предложения."""
        ...


@dataclass(frozen=True, slots=True)
class SteerBranchProposalView:
    """Безопасное представление предложения для карточки чата.

    Attributes:
        proposal_id: Идентификатор для действий владельца.
        preview: Сжатый предпросмотр текста без полного содержимого.
        created_at: Время создания для подписи карточки.
    """

    proposal_id: str
    preview: str
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SteerMessageResult:
    """Итог триажа сообщения активного запуска.

    Ровно один вариант заполнен: `queued` — сообщение в прежней очереди,
    `proposal` — создано pending-предложение отдельной ветки без автозапуска.
    """

    kind: Literal['queued', 'side_branch_proposed']
    queued: QueuedRunMessage | None = None
    proposal: SteerBranchProposalView | None = None


class ResolveSteerProposalAction(StrEnum):
    """Явное действие владельца по pending-предложению."""

    ACCEPT_BRANCH = 'accept_branch'
    ENQUEUE_NOW = 'enqueue_now'
    DISMISS = 'dismiss'


@dataclass(frozen=True, slots=True)
class ResolveSteerProposalCommand:
    """Решение владельца по предложению ветки."""

    user_id: str
    proposal_id: str
    action: ResolveSteerProposalAction | str
    user_role: str = 'user'


@dataclass(frozen=True, slots=True)
class ResolveSteerProposalResult:
    """Результат явного решения по предложению ветки."""

    action: ResolveSteerProposalAction
    proposal_id: str
    conversation_id: str = ''
    run_id: str = ''
    queued: QueuedRunMessage | None = None
    already_resolved: bool = False


@dataclass(frozen=True, slots=True)
class _FallbackDecision:
    """Внутренняя причина fallback в очередь без пользовательского текста."""

    reason: str
    error_type: str | None = None


def branch_conversation_id(proposal_id: str) -> str:
    """Детерминированный id разговора ветки: повтор accept не создаёт второй."""
    return uuid5(NAMESPACE_URL, f'sisyphus:steer-branch:{proposal_id}').hex


def _proposal_view(proposal: SteerBranchProposal) -> SteerBranchProposalView:
    """Собрать безопасное представление предложения для UI."""
    return SteerBranchProposalView(
        proposal_id=proposal.proposal_id,
        preview=steer_proposal_preview(proposal.content),
        created_at=proposal.created_at,
    )


def _resolved_error(status: SteerBranchProposalStatus) -> InvalidCommandError:
    """Единый отказ по уже обработанному предложению."""
    return InvalidCommandError(
        'Предложение уже обработано.',
        details={'reason': 'steer_proposal_resolved', 'status': status.value},
    )


class TriageActiveRunMessageUseCase:
    """Поставить сообщение в очередь либо предложить отдельную ветку."""

    def __init__(
        self,
        *,
        runs: RunRepositoryPort,
        queue: RunMessageQueuePort,
        enqueue: EnqueueRunMessageUseCase,
        proposals: SteerProposalRepositoryPort,
        classifier: SteerTriageClassifierPort | None = None,
        max_side_branch_per_run: int = DEFAULT_MAX_SIDE_BRANCH_PER_RUN,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сценарий триажа активного запуска."""
        self._runs = runs
        self._queue = queue
        self._enqueue = enqueue
        self._proposals = proposals
        self._classifier = classifier
        self._max_side_branch_per_run = max(1, max_side_branch_per_run)
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: str(uuid4()))

    async def execute(self, command: EnqueueRunMessageCommand) -> SteerMessageResult:
        """Проверить сообщение и вернуть очередь либо pending-предложение ветки.

        Raises:
            NotFoundError: Запуск не найден.
            ForbiddenError: Запуск принадлежит другому пользователю.
            IdempotencyConflictError: Ключ связан с другим текстом или решением.
            InvalidCommandError: Запуск неактивен или текст невалиден.
        """
        run, text = await self._require_owned_run(command)
        key = command.idempotency_key.strip()
        fingerprint = steer_content_fingerprint(text)
        if key:
            handled = await self._resolve_existing_key(command=command, text=text, key=key, fingerprint=fingerprint)
            if handled is not None:
                return handled
        if run.status not in QUEUEABLE_RUN_STATUSES:
            raise InvalidCommandError(
                'Запуск не принимает сообщения: он уже завершён или ещё не начат.',
                details={'reason': 'run_closed', 'status': run.status.value},
            )
        if self._classifier is None:
            return await self._enqueue_fallback(command=command, text=text, reason=_FallbackDecision('disabled'))
        pending = await self._proposals.count_pending(user_id=command.user_id, run_id=command.run_id)
        if pending >= self._max_side_branch_per_run:
            return await self._enqueue_fallback(command=command, text=text, reason=_FallbackDecision('pending_limit'))
        active_prompt = (await self._runs.get_input(command.run_id) or '').strip()
        if not active_prompt:
            return await self._enqueue_fallback(
                command=command,
                text=text,
                reason=_FallbackDecision('active_prompt_missing'),
            )
        classification = await self._classify_decision(command, text=text, active_prompt=active_prompt)
        if classification is None or classification.outcome is not SteerTriageOutcome.SIDE_BRANCH:
            return await self._enqueue_fallback(command=command, text=text, reason=None)
        return await self._propose_or_fallback(
            command=command,
            conversation_id=run.conversation_id,
            text=text,
            key=key,
            fingerprint=fingerprint,
        )

    async def _require_owned_run(self, command: EnqueueRunMessageCommand) -> tuple[RunRecord, str]:
        """Проверить владельца запуска и непустой допустимый текст сообщения."""
        run = await self._runs.get(command.run_id)
        if run is None:
            raise NotFoundError('Запуск не найден.', details={'run_id': command.run_id})
        if run.user_id != command.user_id:
            raise ForbiddenError('Писать в запуск может только его владелец.')
        text = command.content.strip()
        if not text:
            raise InvalidCommandError('Пустое сообщение не ставится в очередь.', details={'reason': 'empty_text'})
        if len(text) > MAX_QUEUED_MESSAGE_CHARS:
            raise InvalidCommandError(
                f'Сообщение длиннее {MAX_QUEUED_MESSAGE_CHARS} символов: сократите его.',
                details={'reason': 'text_too_long', 'limit': MAX_QUEUED_MESSAGE_CHARS},
            )
        return run, text

    async def _resolve_existing_key(
        self,
        *,
        command: EnqueueRunMessageCommand,
        text: str,
        key: str,
        fingerprint: str,
    ) -> SteerMessageResult | None:
        """Вернуть результат повтора ключа до вызова классификатора."""
        proposal = await self._proposals.find_by_idempotency(
            user_id=command.user_id,
            run_id=command.run_id,
            idempotency_key=key,
        )
        if proposal is not None:
            if proposal.content_fingerprint != fingerprint:
                raise IdempotencyConflictError(
                    'Ключ идемпотентности уже связан с другим сообщением.',
                    details={'run_id': command.run_id, 'idempotency_key': key},
                )
            if proposal.status is SteerBranchProposalStatus.PENDING:
                return SteerMessageResult(
                    kind='side_branch_proposed',
                    proposal=SteerBranchProposalView(
                        proposal_id=proposal.proposal_id,
                        preview=steer_proposal_preview(text),
                        created_at=proposal.created_at,
                    ),
                )
            raise _resolved_error(proposal.status)
        queued = await self._queue.find_by_idempotency(command.run_id, key)
        if queued is None:
            return None
        if queued_message_fingerprint(queued.content) != queued_message_fingerprint(text):
            raise IdempotencyConflictError(
                'Ключ идемпотентности уже связан с другим сообщением.',
                details={'run_id': command.run_id, 'idempotency_key': key},
            )
        return SteerMessageResult(kind='queued', queued=queued)

    async def _classify_decision(
        self,
        command: EnqueueRunMessageCommand,
        *,
        text: str,
        active_prompt: str,
    ) -> SteerTriageClassification | None:
        """Вызвать классификатор, превратив любой сбой в additive-fallback."""
        if self._classifier is None:
            return None
        try:
            decision = await self._classifier.classify(
                run_id=command.run_id,
                active_prompt=active_prompt,
                message=text,
            )
        except Exception as exc:  # noqa: BLE001 - fallback в очередь не теряет сообщение
            self._log_fallback(command, reason='classifier_exception', error_type=type(exc).__name__)
            return None
        if not isinstance(decision, SteerTriageClassification):
            self._log_fallback(command, reason='invalid_classification', error_type=type(decision).__name__)
            return None
        return decision

    async def _enqueue_fallback(
        self,
        *,
        command: EnqueueRunMessageCommand,
        text: str,
        reason: _FallbackDecision | None,
    ) -> SteerMessageResult:
        """Поставить сообщение прежним сценарием очереди."""
        if reason is not None and reason.reason != 'disabled':
            self._log_fallback(command, reason=reason.reason, error_type=reason.error_type)
        message = await self._enqueue.execute(
            EnqueueRunMessageCommand(
                user_id=command.user_id,
                run_id=command.run_id,
                content=text,
                idempotency_key=command.idempotency_key,
            )
        )
        return SteerMessageResult(kind='queued', queued=message)

    async def _propose_or_fallback(
        self,
        *,
        command: EnqueueRunMessageCommand,
        conversation_id: str,
        text: str,
        key: str,
        fingerprint: str,
    ) -> SteerMessageResult:
        """Создать pending-предложение; при гонке/ошибке вернуть сообщение в очередь."""
        proposal_id = self._id_factory()
        now = self._clock()
        proposal = SteerBranchProposal(
            proposal_id=proposal_id,
            user_id=command.user_id,
            conversation_id=conversation_id,
            run_id=command.run_id,
            content=text,
            idempotency_key=key or f'proposal:{proposal_id}',
            content_fingerprint=fingerprint,
            status=SteerBranchProposalStatus.PENDING,
            created_at=now,
            updated_at=now,
        )
        try:
            stored, _created = await self._proposals.create_pending(
                proposal,
                pending_limit=self._max_side_branch_per_run,
            )
        except IdempotencyConflictError:
            raise
        except InvalidCommandError as exc:
            _log.warning(
                'триаж запуска: предложение не создано',
                extra={
                    'code': 'steer_triage_fallback',
                    'run_id': command.run_id,
                    'outcome': SteerTriageOutcome.ADDITIVE_HINT.value,
                    'confidence': None,
                    'fallback': True,
                    'reason': str(exc.details.get('reason') or 'proposal_create_rejected'),
                    'backend': '',
                    'duration_ms': None,
                    'error_type': type(exc).__name__,
                },
            )
            return await self._enqueue_fallback(command=command, text=text, reason=None)
        except Exception as exc:  # noqa: BLE001 - сбой предложения не теряет сообщение
            self._log_fallback(command, reason='proposal_create_failed', error_type=type(exc).__name__)
            return await self._enqueue_fallback(command=command, text=text, reason=None)
        if stored.status is not SteerBranchProposalStatus.PENDING:
            raise _resolved_error(stored.status)
        _log.info(
            'триаж запуска: предложение ветки создано',
            extra={
                'code': 'steer_branch_proposed',
                'run_id': command.run_id,
                'outcome': SteerTriageOutcome.SIDE_BRANCH.value,
                'confidence': None,
                'fallback': False,
                'reason': 'side_branch',
                'backend': '',
                'duration_ms': None,
                'error_type': None,
            },
        )
        return SteerMessageResult(kind='side_branch_proposed', proposal=_proposal_view(stored))

    @staticmethod
    def _log_fallback(
        command: EnqueueRunMessageCommand,
        *,
        reason: str,
        error_type: str | None,
    ) -> None:
        """Записать структурный fallback без текста сообщения."""
        _log.warning(
            'триаж запуска: сообщение возвращено в очередь',
            extra={
                'code': 'steer_triage_fallback',
                'run_id': command.run_id,
                'outcome': SteerTriageOutcome.ADDITIVE_HINT.value,
                'confidence': None,
                'fallback': True,
                'reason': reason,
                'backend': '',
                'duration_ms': None,
                'error_type': error_type,
            },
        )


class ListSteerProposalsQuery:
    """Pending-предложения ветки активного запуска (только владельцу)."""

    def __init__(self, *, runs: RunRepositoryPort, proposals: SteerProposalRepositoryPort) -> None:
        """Собрать запрос."""
        self._runs = runs
        self._proposals = proposals

    async def execute(
        self,
        *,
        user_id: str,
        conversation_id: str,
        run_id: str,
    ) -> tuple[SteerBranchProposalView, ...]:
        """Вернуть безопасные представления pending-предложений активного запуска.

        Raises:
            NotFoundError: Запуск не найден или принадлежит другому пользователю.
        """
        run = await self._runs.get(run_id)
        if run is None or run.user_id != user_id or (conversation_id and run.conversation_id != conversation_id):
            raise NotFoundError('Запуск не найден.')
        if run.status not in QUEUEABLE_RUN_STATUSES:
            return ()
        records = await self._proposals.list_pending_for_active_run(
            user_id=user_id,
            conversation_id=run.conversation_id,
            run_id=run_id,
            limit=_LIST_LIMIT,
        )
        return tuple(_proposal_view(item) for item in records)


class ResolveSteerProposalUseCase:
    """Явное решение владельца: открыть ветку, добавить сейчас или отклонить."""

    def __init__(
        self,
        *,
        proposals: SteerProposalRepositoryPort,
        runs: RunRepositoryPort,
        enqueue: EnqueueRunMessageUseCase,
        accept_turn: AcceptTurnUseCase,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий решения."""
        self._proposals = proposals
        self._runs = runs
        self._enqueue = enqueue
        self._accept_turn = accept_turn
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(self, command: ResolveSteerProposalCommand) -> ResolveSteerProposalResult:
        """Применить явное действие к pending-предложению владельца.

        Raises:
            NotFoundError: Предложение не найдено или принадлежит другому пользователю.
            InvalidCommandError: Неизвестное действие, предложение уже обработано
                другим действием или исходный запуск больше не принимает сообщения.
        """
        action = _parse_action(command.action)
        proposal = await self._proposals.get_for_user(user_id=command.user_id, proposal_id=command.proposal_id)
        if proposal is None:
            raise NotFoundError('Предложение не найдено.')
        if proposal.status is not SteerBranchProposalStatus.PENDING:
            return _resolved_result(action, proposal)
        if action is ResolveSteerProposalAction.DISMISS:
            return await self._dismiss(command=command, proposal=proposal)
        if action is ResolveSteerProposalAction.ENQUEUE_NOW:
            return await self._enqueue_now(command=command, proposal=proposal)
        return await self._accept_branch(command=command, proposal=proposal)

    async def _dismiss(
        self,
        *,
        command: ResolveSteerProposalCommand,
        proposal: SteerBranchProposal,
    ) -> ResolveSteerProposalResult:
        """CAS `pending -> dismissed` с идемпотентным повтором."""
        updated = await self._proposals.transition_pending(
            user_id=command.user_id,
            proposal_id=proposal.proposal_id,
            new_status=SteerBranchProposalStatus.DISMISSED,
            now=self._clock(),
        )
        if updated is None:
            current = await self._proposals.get_for_user(user_id=command.user_id, proposal_id=proposal.proposal_id)
            if current is not None and current.status is SteerBranchProposalStatus.DISMISSED:
                return ResolveSteerProposalResult(
                    action=ResolveSteerProposalAction.DISMISS,
                    proposal_id=proposal.proposal_id,
                    already_resolved=True,
                )
            raise _resolved_error(current.status if current is not None else proposal.status)
        return ResolveSteerProposalResult(
            action=ResolveSteerProposalAction.DISMISS,
            proposal_id=proposal.proposal_id,
        )

    async def _enqueue_now(
        self,
        *,
        command: ResolveSteerProposalCommand,
        proposal: SteerBranchProposal,
    ) -> ResolveSteerProposalResult:
        """Поставить сообщение в текущий запуск и CAS `pending -> enqueued`."""
        if not proposal.content.strip():
            raise InvalidCommandError('Предложение устарело: текст недоступен.', details={'reason': 'proposal_stale'})
        run = await self._runs.get(proposal.run_id)
        if run is None:
            raise NotFoundError('Запуск не найден.')
        if run.user_id != command.user_id:
            raise ForbiddenError('Управлять очередью может только владелец запуска.')
        if run.status not in QUEUEABLE_RUN_STATUSES:
            raise InvalidCommandError(
                'Запуск уже завершён: сообщение нельзя добавить.',
                details={'reason': 'proposal_stale'},
            )
        message = await self._enqueue.execute(
            EnqueueRunMessageCommand(
                user_id=command.user_id,
                run_id=proposal.run_id,
                content=proposal.content,
                idempotency_key=f'steer-proposal:{proposal.proposal_id}',
            )
        )
        updated = await self._proposals.transition_pending(
            user_id=command.user_id,
            proposal_id=proposal.proposal_id,
            new_status=SteerBranchProposalStatus.ENQUEUED,
            now=self._clock(),
            resolved_conversation_id=proposal.conversation_id,
            resolved_run_id=proposal.run_id,
            resolved_message_id=message.message_id,
        )
        if updated is None:
            current = await self._proposals.get_for_user(user_id=command.user_id, proposal_id=proposal.proposal_id)
            if current is not None and current.status is SteerBranchProposalStatus.ENQUEUED:
                return ResolveSteerProposalResult(
                    action=ResolveSteerProposalAction.ENQUEUE_NOW,
                    proposal_id=proposal.proposal_id,
                    conversation_id=proposal.conversation_id,
                    run_id=proposal.run_id,
                    already_resolved=True,
                )
            _log.warning(
                'триаж запуска: CAS enqueued не применён после постановки',
                extra={
                    'code': 'steer_proposal_cas_lost',
                    'run_id': proposal.run_id,
                    'proposal_id': proposal.proposal_id,
                },
            )
            raise _resolved_error(current.status if current is not None else proposal.status)
        return ResolveSteerProposalResult(
            action=ResolveSteerProposalAction.ENQUEUE_NOW,
            proposal_id=proposal.proposal_id,
            conversation_id=proposal.conversation_id,
            run_id=proposal.run_id,
            queued=message,
        )

    async def _accept_branch(
        self,
        *,
        command: ResolveSteerProposalCommand,
        proposal: SteerBranchProposal,
    ) -> ResolveSteerProposalResult:
        """Создать новый разговор ветки первым ходом и CAS `pending -> accepted`."""
        if not proposal.content.strip():
            raise InvalidCommandError('Предложение устарело: текст недоступен.', details={'reason': 'proposal_stale'})
        source = await self._runs.get(proposal.run_id)
        if source is not None and source.user_id != command.user_id:
            raise NotFoundError('Запуск не найден.')
        conversation_id = branch_conversation_id(proposal.proposal_id)
        modes = {'agent': source.agent_id} if source is not None and source.agent_id else None
        record = await self._accept_turn.execute(
            SubmitTurnCommand(
                user_id=command.user_id,
                user_role=command.user_role,
                conversation_id=conversation_id,
                thread_id=conversation_id,
                prompt=proposal.content,
                modes=modes,
                idempotency_key=f'steer-proposal:{proposal.proposal_id}',
                execution_class='interactive',
            )
        )
        updated = await self._proposals.transition_pending(
            user_id=command.user_id,
            proposal_id=proposal.proposal_id,
            new_status=SteerBranchProposalStatus.ACCEPTED,
            now=self._clock(),
            resolved_conversation_id=record.conversation_id,
            resolved_run_id=record.run_id,
        )
        result = ResolveSteerProposalResult(
            action=ResolveSteerProposalAction.ACCEPT_BRANCH,
            proposal_id=proposal.proposal_id,
            conversation_id=record.conversation_id,
            run_id=record.run_id,
        )
        if updated is None:
            current = await self._proposals.get_for_user(user_id=command.user_id, proposal_id=proposal.proposal_id)
            if current is not None and current.status is SteerBranchProposalStatus.ACCEPTED:
                return ResolveSteerProposalResult(
                    action=result.action,
                    proposal_id=result.proposal_id,
                    conversation_id=current.resolved_conversation_id or record.conversation_id,
                    run_id=current.resolved_run_id or record.run_id,
                    already_resolved=True,
                )
            _log.warning(
                'триаж запуска: CAS accepted не применён после создания ветки',
                extra={
                    'code': 'steer_proposal_cas_lost',
                    'run_id': record.run_id,
                    'proposal_id': proposal.proposal_id,
                },
            )
            return result
        return result


def _parse_action(raw: ResolveSteerProposalAction | str) -> ResolveSteerProposalAction:
    """Привести действие к перечислению либо отклонить неизвестное."""
    if isinstance(raw, ResolveSteerProposalAction):
        return raw
    try:
        return ResolveSteerProposalAction(str(raw))
    except ValueError as exc:
        raise InvalidCommandError(
            'Неизвестное действие предложения.', details={'reason': 'invalid_steer_action'}
        ) from exc


def _resolved_result(
    action: ResolveSteerProposalAction,
    proposal: SteerBranchProposal,
) -> ResolveSteerProposalResult:
    """Вернуть идемпотентный ответ для уже обработанного предложения."""
    if action is ResolveSteerProposalAction.DISMISS and proposal.status is SteerBranchProposalStatus.DISMISSED:
        return ResolveSteerProposalResult(
            action=action,
            proposal_id=proposal.proposal_id,
            already_resolved=True,
        )
    if action is ResolveSteerProposalAction.ENQUEUE_NOW and proposal.status is SteerBranchProposalStatus.ENQUEUED:
        return ResolveSteerProposalResult(
            action=action,
            proposal_id=proposal.proposal_id,
            conversation_id=proposal.conversation_id,
            run_id=proposal.run_id,
            already_resolved=True,
        )
    if action is ResolveSteerProposalAction.ACCEPT_BRANCH and proposal.status is SteerBranchProposalStatus.ACCEPTED:
        return ResolveSteerProposalResult(
            action=action,
            proposal_id=proposal.proposal_id,
            conversation_id=proposal.resolved_conversation_id or '',
            run_id=proposal.resolved_run_id or '',
            already_resolved=True,
        )
    raise _resolved_error(proposal.status)
