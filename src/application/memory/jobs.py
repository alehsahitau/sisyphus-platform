"""Durable pipeline извлечения памяти после завершённого run.

Почему job, а не запись в `_finish`: процесс может упасть между финалом run и
извлечением; job переживает рестарт, а `memory_epoch` в нём отбрасывает работу
после Forget All. Полный текст сегмента в job не хранится — processor читает
пользовательские ходы из `app.messages` по `run_id`.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src.application.errors import InvalidCommandError, MemoryEpochChangedError
from src.application.memory.dto import MEMORY_JOB_PAUSED_RETRY, MemoryJob, ProposeMemoryCommand
from src.application.shared.observability import TraceContextFactory
from src.domain.memory import AssertionMode, MemoryOrigin

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from src.application.conversations.history import ConversationHistoryService
    from src.application.memory.extraction import MemoryExtractorPort
    from src.application.memory.jobs_ports import MemoryJobRepositoryPort
    from src.application.memory.service import MemoryService

__all__ = ['MemoryJobService', 'TraceContextFactory']

_log = logging.getLogger(__name__)


class _Precheck(StrEnum):
    """Результат pre-check: можно исполнять, терминал уже записан или пауза."""

    OK = 'ok'
    DISCARDED = 'discarded'
    DEFERRED = 'deferred'
    LOST = 'lost'


@dataclass(frozen=True, slots=True)
class _UserSegment:
    """Пользовательский сегмент запуска, склеенный для extractor'а.

    Attributes:
        text: Все ходы запуска через пустую строку в хронологическом порядке.
        source_refs: Ссылки на каждое сообщение сегмента и на сам запуск.
    """

    text: str
    source_refs: tuple[dict[str, Any], ...]


@dataclass(slots=True)
class MemoryJobService:
    """Постановка и обработка durable memory jobs."""

    jobs: MemoryJobRepositoryPort
    memory: MemoryService
    history: ConversationHistoryService
    extractor: MemoryExtractorPort
    clock: Callable[[], datetime] | None = None
    lease_seconds: float = 600.0
    trace_context: TraceContextFactory | None = None

    def __post_init__(self) -> None:
        """Подставить часы, если не переданы."""
        if self.clock is None:
            self.clock = lambda: datetime.now(tz=UTC)

    def _now(self) -> datetime:
        """Текущее время (детерминируется в тестах)."""
        return self.clock() if self.clock is not None else datetime.now(tz=UTC)

    async def enqueue_from_run(self, *, user_id: str, run_id: str, run_created_at: datetime | None = None) -> bool:
        """Поставить job после completed run (если память и запись включены).

        Пока пользователь приостановил запись, работа не создаётся: снятие паузы
        доставит run через reconciliation, а не через уже завершённый финал.
        Возвращает `True`, если репозиторий создал новую запись job.
        """
        policy = self.memory.policy
        if not policy.write_enabled or not (policy.semantic_candidates_enabled or policy.episodic_enabled):
            return False
        state = await self.memory.user_state(user_id)
        if state.write_paused:
            _log.debug(
                'memory job не поставлен: запись памяти приостановлена',
                extra={'user_id': user_id, 'run_id': run_id},
            )
            return False
        now = self._now()
        job = MemoryJob(
            job_id=uuid4(),
            user_id=user_id,
            source_segment_id=run_id,
            memory_epoch=state.memory_epoch,
            run_created_at=run_created_at,
            created_at=now,
            updated_at=now,
        )
        return await self.jobs.enqueue(job) is not None

    async def reconcile(self, *, limit: int = 20, lookback: timedelta = timedelta(days=7)) -> int:
        """Доставить jobs завершённым runs, у которых запись потерялась.

        Job ставится после фиксации терминального статуса отдельной операцией;
        падение между ними оставляет run без извлечения. Reconciliation
        идемпотентен: enqueue не создаёт дубликат для существующего сегмента.
        Создаёт недостающие jobs и возвращает их число.
        """
        rows = await self.jobs.list_completed_without_job(
            created_after=self._now() - lookback,
            limit=limit,
        )
        created = 0
        for user_id, run_id, created_at in rows:
            if await self.enqueue_from_run(user_id=user_id, run_id=run_id, run_created_at=created_at):
                created += 1
        return created

    async def process_pending(self, *, limit: int = 10) -> int:
        """Обработать pending jobs; вернуть число завершённых/отброшенных.

        Меняет статусы jobs и предлагает/записывает память через `MemoryService`;
        сбой отдельного job помечается `failed` и не прерывает обработку остальных.
        """
        processed = 0
        for job in await self.jobs.list_pending(now=self._now(), limit=limit):
            try:
                if await self._process(job):
                    processed += 1
            except Exception as exc:  # noqa: BLE001 - job не должен ронять worker
                _log.error(
                    'memory job завершился сбоем',
                    extra={'job_id': job.job_id, 'user_id': job.user_id, 'error_type': type(exc).__name__},
                    exc_info=True,
                )
                await self._mark_failed(
                    job,
                    error=type(exc).__name__,
                    expected_updated_at=job.updated_at,
                    expected_lease_until=job.lease_until,
                )
        return processed

    async def _mark_failed(
        self,
        job: MemoryJob,
        *,
        error: str,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> None:
        """Зафиксировать сбой job; потерянное владение (CAS-отказ) не глотать."""
        failed = await self.jobs.mark_failed(
            job_id=job.job_id,
            error=error,
            now=self._now(),
            expected_updated_at=expected_updated_at,
            expected_lease_until=expected_lease_until,
        )
        if not failed:
            _log.warning(
                'memory job не помечен failed: владение потеряно',
                extra={'job_id': job.job_id, 'user_id': job.user_id, 'error_type': 'cas_conflict'},
            )

    async def _discard_stale(
        self,
        job: MemoryJob,
        *,
        now: datetime,
        lease_until: datetime,
        expected_updated_at: datetime | None,
    ) -> bool:
        """Отбросить job, если Forget All обогнал извлечение.

        `mark_completed` здесь нельзя: запись не создана, и job не должна
        выглядеть успешной. `discarded` — терминальный и честный статус.
        """
        discarded = await self.jobs.mark_discarded(
            job_id=job.job_id,
            reason='stale_epoch',
            now=now,
            expected_updated_at=expected_updated_at,
            expected_lease_until=lease_until,
        )
        if discarded:
            _log.warning(
                'memory job отброшен: устаревшая эпоха памяти',
                extra={'job_id': job.job_id, 'user_id': job.user_id, 'job_epoch': job.memory_epoch},
            )
            await self.memory.record_system_event(
                job.user_id,
                'memory.job.discarded_stale_epoch',
                {'reason': 'stale_epoch'},
            )
        return discarded

    async def process_claimed(
        self,
        job: MemoryJob,
        *,
        lease_until: datetime,
        now: datetime | None = None,
    ) -> bool:
        """Обработать job, который уже захвачен task-loop'ом.

        Epoch и `write_paused` проверяются **после** claim: stale-epoch должен
        стать терминальным `discarded`, а пауза — `deferred` с токенами claim'а.
        Возвращает `True`, если job завершён, отброшен или помечен `failed`;
        `False` — при потере владения или отложенной обработке.
        """
        effective_now = now or self._now()
        claim_key = job.updated_at
        prechecked = await self._precheck(
            job,
            now=effective_now,
            expected_updated_at=claim_key,
            expected_lease_until=lease_until,
        )
        if prechecked is not _Precheck.OK:
            return prechecked is _Precheck.DISCARDED
        return await self._execute_claimed(
            job,
            now=effective_now,
            lease_until=lease_until,
            expected_updated_at=claim_key,
        )

    async def _process(self, job: MemoryJob) -> bool:
        """Обработать pending job: precheck, затем claim и extraction.

        Пауза записи проверяется до claim, чтобы не расходовать attempts;
        после claim повторная проверка живёт в `process_claimed`.
        """
        now = self._now()
        prechecked = await self._precheck(
            job,
            now=now,
            expected_updated_at=job.updated_at,
            expected_lease_until=job.lease_until,
        )
        if prechecked is not _Precheck.OK:
            return prechecked is _Precheck.DISCARDED
        segment = await self._user_segment(job)
        if segment is None:
            return await self._discard_missing_segment(
                job,
                now=now,
                expected_updated_at=job.updated_at,
                expected_lease_until=job.lease_until,
            )
        lease_until = now + timedelta(seconds=self.lease_seconds)
        claimed = await self.jobs.try_mark_running(
            job_id=job.job_id,
            now=now,
            expected_updated_at=job.updated_at,
            lease_until=lease_until,
        )
        if not claimed:
            return False
        return await self._execute_claimed(
            job,
            now=now,
            lease_until=lease_until,
            segment=segment,
            expected_updated_at=now,
        )

    async def _user_segment(self, job: MemoryJob) -> _UserSegment | None:
        """Склеить пользовательские ходы запуска для extractor'а.

        Возвращает `None`, если у запуска нет непустых ходов: извлекать нечего.
        Порядок ходов задаёт хранилище (`created_at`, `message_id`); ограничения
        длины применяют extractor и `record_episodic`, а не этот метод.
        """
        messages = tuple(
            message
            for message in await self.history.user_messages_for_run(job.source_segment_id)
            if message.content.strip()
        )
        if not messages:
            return None
        message_refs = tuple({'type': 'message', 'id': message.message_id} for message in messages)
        return _UserSegment(
            text='\n\n'.join(message.content.strip() for message in messages),
            source_refs=(*message_refs, {'type': 'run', 'id': job.source_segment_id}),
        )

    async def _discard_missing_segment(
        self,
        job: MemoryJob,
        *,
        now: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Отбросить job без пользовательского текста честным терминальным статусом."""
        _log.warning(
            'memory job отброшен: сегмент сообщения отсутствует',
            extra={'job_id': job.job_id, 'user_id': job.user_id, 'run_id': job.source_segment_id},
        )
        return await self.jobs.mark_discarded(
            job_id=job.job_id,
            reason='missing_segment',
            now=now,
            expected_updated_at=expected_updated_at,
            expected_lease_until=expected_lease_until,
        )

    async def _precheck(
        self,
        job: MemoryJob,
        *,
        now: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> _Precheck:
        """Отсеять stale-epoch и write_paused.

        Returns:
            `OK` — можно исполнять; `DISCARDED` — stale-epoch записан;
            `LOST` — claim уже чужой; `DEFERRED` — пауза записи.
        """
        state = await self.memory.user_state(job.user_id)
        if job.memory_epoch < state.memory_epoch or (
            job.run_created_at is not None
            and state.epoch_updated_at is not None
            and job.run_created_at < state.epoch_updated_at
        ):
            discarded = await self.jobs.mark_discarded(
                job_id=job.job_id,
                reason='stale_epoch',
                now=now,
                expected_updated_at=expected_updated_at,
                expected_lease_until=expected_lease_until,
            )
            if discarded:
                _log.warning(
                    'memory job отброшен: устаревшая эпоха памяти',
                    extra={'job_id': job.job_id, 'user_id': job.user_id, 'job_epoch': job.memory_epoch},
                )
                await self.memory.record_system_event(
                    job.user_id,
                    'memory.job.discarded_stale_epoch',
                    {'reason': 'stale_epoch'},
                )
            return _Precheck.DISCARDED if discarded else _Precheck.LOST
        if state.write_paused:
            deferred = await self.jobs.mark_deferred(
                job_id=job.job_id,
                reason='write_paused',
                now=now,
                retry_at=now + MEMORY_JOB_PAUSED_RETRY,
                expected_updated_at=expected_updated_at,
                expected_lease_until=expected_lease_until,
            )
            if deferred:
                _log.debug(
                    'memory job отложен: запись памяти приостановлена',
                    extra={'job_id': job.job_id, 'user_id': job.user_id},
                )
            return _Precheck.DEFERRED
        return _Precheck.OK

    async def _execute_claimed(
        self,
        job: MemoryJob,
        *,
        now: datetime,
        lease_until: datetime,
        segment: _UserSegment | None = None,
        expected_updated_at: datetime | None = None,
    ) -> bool:
        """Извлечь память из пользовательского сегмента; job уже `running` и наш.

        `expected_updated_at` — CAS-ключ claim'а; `now` — метка времени записи.
        `segment` передаёт уже прочитанные ходы, чтобы не читать их дважды.
        """
        claim_key = expected_updated_at or now
        if segment is None:
            segment = await self._user_segment(job)
        if segment is None:
            return await self._discard_missing_segment(
                job,
                now=now,
                expected_updated_at=claim_key,
                expected_lease_until=lease_until,
            )
        try:
            with self._extraction_trace(job):
                candidates = await self.extractor.aextract(segment.text)
            for candidate in candidates:
                if await self.jobs.is_suppressed(
                    user_id=job.user_id,
                    source_segment_id=job.source_segment_id,
                    slot_key=candidate.slot_key,
                    now=now,
                ):
                    continue
                try:
                    await self.memory.propose(
                        ProposeMemoryCommand(
                            user_id=job.user_id,
                            slot_key=candidate.slot_key,
                            value=candidate.value,
                            origin_type=MemoryOrigin.USER_MESSAGE,
                            assertion_mode=AssertionMode.INFERRED,
                            source_segment_id=job.source_segment_id,
                            run_id=job.source_segment_id,
                            source_refs=segment.source_refs,
                            content=candidate.content,
                            expected_memory_epoch=job.memory_epoch,
                        )
                    )
                except MemoryEpochChangedError:
                    return await self._discard_stale(
                        job,
                        now=now,
                        lease_until=lease_until,
                        expected_updated_at=claim_key,
                    )
                except InvalidCommandError as exc:
                    # Кандидат отклонён (запись выключена, слот занят и т.п.):
                    # job продолжается, но пропуск обязан быть виден в отладке.
                    _log.debug(
                        'memory-кандидат пропущен',
                        extra={
                            'job_id': job.job_id,
                            'user_id': job.user_id,
                            'slot_key': candidate.slot_key,
                            'error_type': type(exc).__name__,
                            'code': exc.code,
                        },
                    )
                    continue

            if self.memory.policy.episodic_enabled and not await self.jobs.is_suppressed(
                user_id=job.user_id,
                source_segment_id=job.source_segment_id,
                slot_key='episodic',
                now=now,
            ):
                try:
                    await self.memory.record_episodic(
                        user_id=job.user_id,
                        content=segment.text,
                        source_refs=segment.source_refs,
                        run_id=job.source_segment_id,
                        source_segment_id=job.source_segment_id,
                        expected_memory_epoch=job.memory_epoch,
                    )
                except MemoryEpochChangedError:
                    return await self._discard_stale(
                        job,
                        now=now,
                        lease_until=lease_until,
                        expected_updated_at=claim_key,
                    )
        except Exception as exc:  # noqa: BLE001 - job не должен ронять worker
            _log.error(
                'memory job не обработан, помечен failed',
                extra={'job_id': job.job_id, 'user_id': job.user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._mark_failed(
                job,
                error=type(exc).__name__,
                expected_updated_at=claim_key,
                expected_lease_until=lease_until,
            )
            return True

        return await self.jobs.mark_completed(
            job_id=job.job_id,
            now=self._now(),
            expected_updated_at=claim_key,
            expected_lease_until=lease_until,
        )

    @contextlib.contextmanager
    def _extraction_trace(self, job: MemoryJob) -> Generator[None, None, None]:
        """Привязать спаны LLM-экстракции к пользователю и запуску.

        Без этой привязки спаны memory-worker уходили в Phoenix без `user.id` и
        `run_id`, поэтому их нельзя было сопоставить ни с пользователем, ни с
        запуском. Обёртка покрывает только вызов extractor'а: остальная запись
        памяти не создаёт LLM-спанов и не должна наследовать эту корреляцию.
        """
        if self.trace_context is None:
            yield
            return
        with self.trace_context(
            user_id=str(job.user_id),
            metadata={'run_id': job.source_segment_id, 'job_id': str(job.job_id)},
            tags=['memory_extractor'],
        ):
            yield
