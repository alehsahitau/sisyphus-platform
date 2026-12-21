"""Жизненный цикл запусков: отмена и истечение подтверждений.

`CancelRunUseCase`:
    * `accepted`/`awaiting_decision` — исполнения нет, запуск завершается сразу:
      proposals гасятся, пишется `run.terminal`, вход удаляется;
    * `running` — выставляется durable-флаг `cancel_requested_at`; worker
      останавливается кооперативно и фиксирует `cancelled`.

`ExpireStaleProposalsUseCase`:
    * proposals терминальных запусков нельзя подтверждать (иначе side effect выполнялся бы без
      продолжения графа) → `expired`;
    * proposals, ждущие решения дольше TTL, гасятся, а зависший `awaiting_decision`
      переводится в `failed(approval_expired)` — иначе Q1 навсегда блокирует разговор.

Модуль зависит только от портов и каталога событий.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src.application.approvals.dto import ProposalStatus
from src.application.approvals.ports import BatchProposalRepositoryPort
from src.application.errors import ForbiddenError, NotFoundError
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.dto import RunEventRecord
from src.application.runs.policy import CANCELLED_MESSAGE, terminal_payload
from src.application.shared.time_limits import ONE_DAY_TTL

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from src.application.approvals.dto import Proposal
    from src.application.approvals.ports import ProposalRepositoryPort
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord

_log = logging.getLogger(__name__)

#: TTL подтверждения по умолчанию (сутки).
DEFAULT_APPROVAL_TTL = ONE_DAY_TTL

#: Безопасное сообщение об истечении подтверждения.
EXPIRED_MESSAGE = 'Подтверждение истекло. Повторите запрос.'


@dataclass(frozen=True, slots=True)
class CancelRunCommand:
    """Команда отмены запуска.

    Attributes:
        actor_user_id: Проверенный principal.
        run_id: Запуск, который нужно отменить.
    """

    actor_user_id: str
    run_id: str


async def _finalize_terminal(
    runs: RunCoordinator,
    record: RunRecord,
    payload: dict[str, Any],
    status: RunStatus,
    *,
    id_factory: Callable[[], str],
) -> RunRecord | None:
    """Атомарно записать статус и `run.terminal`; проигравший гонку получает запись.

    Отмена и TTL не владеют lease, но всё равно пишут через `finalize`: иначе
    два процесса могли бы добавить два terminal-события с разными `event_id`.
    """
    factory = EventFactory(
        run_id=record.run_id,
        conversation_id=record.conversation_id,
        id_factory=id_factory,
        start_seq=await runs.last_seq(record.run_id) + 1,
    )
    event = RunEventRecord.from_envelope(factory.emit(EventKind.RUN_TERMINAL, dict(payload)))
    error = payload.get('error')
    try:
        return await runs.finalize(
            record.run_id,
            status=status,
            event=event,
            error=error if isinstance(error, dict) else None,
        )
    except NotFoundError:
        # Другой процесс уже закрыл запуск: отдаём актуальную запись без второго события.
        return await runs.get(record.run_id)


class CancelRunUseCase:
    """Отменить запуск: сразу для пауз/очереди, кооперативно для исполняющегося."""

    def __init__(
        self,
        *,
        runs: RunCoordinator,
        proposals: ProposalRepositoryPort,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            runs: Координатор durable-состояния.
            proposals: Хранилище предложений (гасятся при отмене).
            clock: Источник времени.
            id_factory: Генератор `event_id`.
        """
        self._runs = runs
        self._proposals = proposals
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: uuid4().hex)

    async def execute(self, command: CancelRunCommand) -> RunRecord:
        """Отменить запуск.

        Args:
            command: Проверенный principal и `run_id`.

        Returns:
            Актуальная запись запуска (`cancelled`, если исполнения не было;
            иначе — с `cancel_requested_at`).

        Raises:
            NotFoundError: Запуск не найден.
            ForbiddenError: Отменяет не владелец.
        """
        record = await self._runs.get(command.run_id)
        if record is None:
            raise NotFoundError('Запуск не найден.', details={'run_id': command.run_id})
        if record.user_id != command.actor_user_id:
            raise ForbiddenError('Отменить запуск может только его владелец.')
        if record.is_terminal:
            return record

        if record.status is RunStatus.RUNNING:
            requested = await self._runs.request_cancel(record.run_id)
            _log.info('запрошена кооперативная отмена запуска', extra={'run_id': record.run_id})
            return requested

        now = self._clock()
        await self._proposals.expire_pending_by_run(run_id=record.run_id, now=now)
        payload = terminal_payload(RunStatus.CANCELLED, 'cancelled', CANCELLED_MESSAGE)
        updated = await _finalize_terminal(
            self._runs,
            record,
            payload,
            RunStatus.CANCELLED,
            id_factory=self._id_factory,
        )
        if updated is None:
            raise NotFoundError('Запуск не найден.', details={'run_id': record.run_id})
        if updated.status is RunStatus.RUNNING:
            # Пока шла отмена, worker успел захватить запуск: терминальный статус
            # без владельца lease не пишется, отмена становится кооперативной.
            requested = await self._runs.request_cancel(record.run_id)
            _log.info('отмена запрошена: запуск уже исполняется', extra={'run_id': record.run_id})
            return requested
        if not updated.is_terminal:
            # Статус изменился не в терминальный и не в running: отдаём актуальную
            # запись, не выдавая её за отменённую.
            _log.warning(
                'отмена не применена: статус запуска изменился',
                extra={'run_id': record.run_id, 'status': updated.status.value},
            )
            return updated
        if updated.status is RunStatus.CANCELLED:
            _log.info('запуск отменён', extra={'run_id': record.run_id, 'previous': record.status.value})
        else:
            _log.info(
                'отмена не потребовалась: запуск уже завершён',
                extra={'run_id': record.run_id, 'status': updated.status.value},
            )
        return updated


class ExpireStaleProposalsUseCase:
    """Погасить proposals терминальных/просроченных запусков и закрыть зависшие паузы."""

    def __init__(
        self,
        *,
        runs: RunCoordinator,
        proposals: ProposalRepositoryPort,
        ttl: timedelta = DEFAULT_APPROVAL_TTL,
        batch_size: int = 500,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            runs: Координатор durable-состояния.
            proposals: Хранилище предложений.
            ttl: Сколько proposal может ждать решения.
            batch_size: Размер пачки pending-предложений за один проход.
            clock: Источник времени.
            id_factory: Генератор `event_id`.
        """
        self._runs = runs
        self._proposals = proposals
        self._ttl = ttl
        self._batch_size = max(1, batch_size)
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: uuid4().hex)

    async def execute(self) -> int:
        """Погасить устаревшие предложения; вернуть их количество."""
        now = self._clock()
        cutoff = now - self._ttl
        expired = 0
        stale_run_ids: set[str] = set()
        pending = await self._proposals.list_pending(limit=self._batch_size)
        if pending:
            runs = await self._runs.get_many(tuple({proposal.run_id for proposal in pending}))
            candidates: list[Proposal] = []
            stale_proposals: set[str] = set()
            for proposal in pending:
                run = runs.get(proposal.run_id)
                terminal = run is None or run.is_terminal
                stale = (
                    run is not None
                    and run.status is RunStatus.AWAITING_DECISION
                    and proposal.created_at is not None
                    and proposal.created_at <= cutoff
                )
                if not (terminal or stale):
                    continue
                candidates.append(proposal)
                if stale:
                    stale_proposals.add(proposal.proposal_id)
            if candidates:
                expired_ids = await self._expire_batch(candidates, now=now)
                expired = len(expired_ids)
                stale_run_ids = {
                    proposal.run_id
                    for proposal in candidates
                    if proposal.proposal_id in expired_ids and proposal.proposal_id in stale_proposals
                }
        if stale_run_ids:
            await self._fail_expired_runs((await self._runs.get_many(tuple(stale_run_ids))).values())
        await self._fail_awaiting_without_pending(cutoff=cutoff)
        if expired:
            _log.info('погашены устаревшие предложения', extra={'count': expired})
        return expired

    async def _expire_batch(self, proposals: list[Proposal], *, now: datetime) -> set[str]:
        """Погасить кандидатов батчем; вернуть id фактически погашенных."""
        if isinstance(self._proposals, BatchProposalRepositoryPort):
            updated = await self._proposals.expire_pending_many(
                [proposal.proposal_id for proposal in proposals],
                now=now,
            )
            return {item.proposal_id for item in updated if item.status is ProposalStatus.EXPIRED}
        # Узкие двойники порта без пакетного метода доходят поэлементным путём.
        expired_ids: set[str] = set()
        for proposal in proposals:
            if await self._expire(proposal, now) is not None:
                expired_ids.add(proposal.proposal_id)
        return expired_ids

    async def _fail_awaiting_without_pending(self, *, cutoff: datetime) -> None:
        """Закрыть запуски, у которых все решения приняты, но продолжение не стартовало.

        Без этого `awaiting_decision` без pending-предложений не видит ни TTL, ни
        reconcile, и разговор остаётся занятым до ручного продолжения.
        """
        awaiting = await self._runs.list_awaiting_before(cutoff=cutoff, limit=self._batch_size)
        if not awaiting:
            return
        if isinstance(self._proposals, BatchProposalRepositoryPort):
            run_ids = tuple(run.run_id for run in awaiting)
            with_pending = set(await self._proposals.list_run_ids_with_pending(run_ids=run_ids))
            candidates = [run for run in awaiting if run.run_id not in with_pending]
        else:
            candidates = []
            for run in awaiting:
                proposals = await self._proposals.list_by_run(run_id=run.run_id)
                if any(item.status is ProposalStatus.PENDING for item in proposals):
                    continue
                candidates.append(run)
        if not candidates:
            return
        fresh = await self._runs.get_many(tuple(run.run_id for run in candidates))
        await self._fail_expired_runs(tuple(fresh[run.run_id] for run in candidates if run.run_id in fresh))

    async def _expire(self, proposal: Proposal, now: datetime) -> Proposal | None:
        """Погасить предложение; вернуть его, если статус действительно изменился."""
        before = proposal.status
        updated = await self._proposals.expire(proposal.proposal_id, now=now)
        if updated is None or updated.status is before or updated.status.value != 'expired':
            return None
        return updated

    async def _fail_expired_runs(self, records: Iterable[RunRecord]) -> None:
        """Перевести зависшие `awaiting_decision` в `failed(approval_expired)`."""
        for record in records:
            if record.status is not RunStatus.AWAITING_DECISION:
                continue
            payload = terminal_payload(RunStatus.FAILED, 'approval_expired', EXPIRED_MESSAGE)
            updated = await _finalize_terminal(
                self._runs,
                record,
                payload,
                RunStatus.FAILED,
                id_factory=self._id_factory,
            )
            if updated is None or updated.error_code != 'approval_expired':
                _log.warning('статус истёкшего подтверждения не применён', extra={'run_id': record.run_id})
                continue
            _log.warning('подтверждение истекло, запуск завершён', extra={'run_id': record.run_id})


__all__ = [
    'CANCELLED_MESSAGE',
    'DEFAULT_APPROVAL_TTL',
    'EXPIRED_MESSAGE',
    'CancelRunCommand',
    'CancelRunUseCase',
    'ExpireStaleProposalsUseCase',
]
