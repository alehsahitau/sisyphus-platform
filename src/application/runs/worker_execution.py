"""Исполнение захваченного durable-запуска: поток рантайма, дельты и потеря lease.

Модуль содержит `WorkerExecutionMixin`: методы, которые берут уже захваченный
(claim) запуск и доводят его до терминального события. Оркестрацию цикла
(claim/reconcile/слоты) держит `RunWorker`, фиксацию результата — `WorkerFinalizeMixin`.

Поток читается конкурентно с heartbeat: потеря lease, запрос отмены или остановка
worker'а прекращают чтение, но уже полученный терминал не выбрасывается.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING

from src.application.errors import CONTROL_FLOW_EXCEPTIONS, ApplicationError
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.budget import resume_budget
from src.application.runs.dto import RunEventRecord, RunLease
from src.application.runs.policy import (
    CANCELLED_MESSAGE,
    CHECKPOINT_RESUME_MARKER,
    INTERNAL_ERROR_MESSAGE,
    terminal_payload,
)
from src.application.runs.queue import MAX_QUEUED_MESSAGES
from src.application.shared.dto import RunRequest
from src.application.shared.ports import ResumeRequest, RunSteeringPort

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
    from typing import Any

    from src.application.approvals.ports import ProposalRepositoryPort
    from src.application.events import EventEnvelope, RuntimeEvent
    from src.application.mcp.ports import MCPRunCredentialPort
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import RunMessageQueuePort
    from src.application.shared.ports import RunExecutorPort, RunResumerPort

_log = logging.getLogger(__name__)


@asynccontextmanager
async def _closing(stream: AsyncIterator[RuntimeEvent]) -> AsyncGenerator[AsyncIterator[RuntimeEvent], None]:
    """Закрыть асинхронный поток при выходе (в том числе при потере lease)."""
    try:
        yield stream
    finally:
        aclose = getattr(stream, 'aclose', None)
        if aclose is not None:
            with suppress(Exception):
                await aclose()


#: Размер очереди насоса: держит поток в одной задаче и даёт backpressure.
_PUMP_QUEUE_SIZE = 64

#: Сколько раз за запуск можно прервать ход ради очереди. Защита от цикла
#: «остановить и доставить» и от бесконечного resume.
MAX_STEER_SEGMENTS = 5


class _StopReason(StrEnum):
    """Причина остановки чтения runtime-потока."""

    LOST = 'lost'
    CANCELLED = 'cancelled'
    DELETED = 'deleted'
    SHUTDOWN = 'shutdown'
    STEER = 'steer'


async def _wait_for_stop(
    lost: asyncio.Event,
    cancelled: asyncio.Event,
    deleted: asyncio.Event,
    shutdown: asyncio.Event,
    steer: asyncio.Event | None = None,
) -> _StopReason:
    """Дождаться первой причины остановки: lease, cancel, удаление, shutdown, steer."""
    tasks = {
        asyncio.create_task(lost.wait()): _StopReason.LOST,
        asyncio.create_task(cancelled.wait()): _StopReason.CANCELLED,
        asyncio.create_task(deleted.wait()): _StopReason.DELETED,
        asyncio.create_task(shutdown.wait()): _StopReason.SHUTDOWN,
    }
    if steer is not None:
        tasks[asyncio.create_task(steer.wait())] = _StopReason.STEER
    try:
        await asyncio.wait(set(tasks), return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if lost.is_set():
        return _StopReason.LOST
    if deleted.is_set():
        return _StopReason.DELETED
    if cancelled.is_set():
        return _StopReason.CANCELLED
    if steer is not None and steer.is_set():
        return _StopReason.STEER
    return _StopReason.SHUTDOWN


def _ownership_stop(
    lost: asyncio.Event,
    deleted: asyncio.Event,
    cancelled: asyncio.Event,
) -> _StopReason | None:
    """Причина потери права исполнения в порядке приоритета: lease, удаление, отмена.

    Возвращает `None`, пока попытка владеет запуском и аккаунт не удалён.
    """
    if lost.is_set():
        return _StopReason.LOST
    if deleted.is_set():
        return _StopReason.DELETED
    if cancelled.is_set():
        return _StopReason.CANCELLED
    return None


def _stop_reason(
    reason: _StopReason,
    lost: asyncio.Event,
    deleted: asyncio.Event,
    cancelled: asyncio.Event,
) -> _StopReason:
    """Не отдавать `steer`, если попытка уже не вправе писать в этот запуск.

    «Отправить сейчас» — просьба владельца, а не право на чужой запуск: потеря
    lease, удаление аккаунта или отмена важнее доставки очереди, иначе новая
    попытка получила бы checkpoint-запись и снятый флаг от прежней.
    """
    if reason is not _StopReason.STEER:
        return reason
    return _ownership_stop(lost, deleted, cancelled) or reason


def _log_stop(run_id: str, reason: _StopReason) -> None:
    """Записать причину остановки чтения потока."""
    if reason is _StopReason.LOST:
        _log.warning('lease запуска потерян, исполнение остановлено', extra={'run_id': run_id})
    elif reason is _StopReason.CANCELLED:
        _log.info('исполнение остановлено по запросу отмены', extra={'run_id': run_id})
    elif reason is _StopReason.DELETED:
        _log.warning('исполнение остановлено: аккаунт удалён', extra={'run_id': run_id})
    elif reason is _StopReason.STEER:
        _log.info('ход прерван для немедленной доставки очереди', extra={'run_id': run_id})
    elif reason is _StopReason.SHUTDOWN:
        _log.info('worker останавливается, чтение запуска прервано', extra={'run_id': run_id})


def _resume_decisions(payload: dict[str, Any] | None) -> tuple[dict[str, str], ...]:
    """Достать решения HITL из `resume_payload` (недоверенных данных там нет)."""
    raw = (payload or {}).get('decisions')
    if not isinstance(raw, list):
        return ()
    decisions: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, dict) and item.get('type') in {'approve', 'reject'}:
            decisions.append({'type': str(item['type'])})
    return tuple(decisions)


def _provider_key(secrets: Mapping[str, str], provider: str) -> str:
    """Достать ключ выбранного провайдера из кратковременных секретов запуска."""
    if not secrets or not provider:
        return ''
    return str(secrets.get(f'llm:{provider}') or '').strip()


class _DeltaBuffer:
    """Батчирование `message.delta` перед записью в журнал.

    Флаш срабатывает по порогу символов или по интервалу от первого
    несохранённого фрагмента: при медленной модели без таймера текст оставался
    бы невидимым до следующего токена, а на границах инструментов хвост вылетал
    бы пачкой.
    """

    def __init__(
        self,
        *,
        factory: EventFactory,
        threshold: int,
        emitter: Callable[[EventEnvelope], Awaitable[None]],
        interval: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Собрать буфер.

        Args:
            factory: Фабрика последовательности событий запуска.
            threshold: Минимальная длина накопленного текста для записи.
            emitter: Асинхронная запись конверта в журнал.
            interval: Потолок паузы между записями в секундах; `0` — только порог.
            clock: Источник монотонного времени (тесты подменяют фейком).
        """
        self._factory = factory
        self._threshold = threshold
        self._emit = emitter
        self._interval = max(0.0, interval)
        self._clock = clock
        self._chunks: list[str] = []
        self._size = 0
        self._pending_since: float | None = None

    async def push(self, text: str) -> None:
        """Добавить дельту и записать её, если накоплен порог или истёк интервал."""
        if text:
            self._chunks.append(text)
            self._size += len(text)
            if self._pending_since is None:
                self._pending_since = self._clock()
        if self._size >= self._threshold or self.remaining() == 0.0:
            await self.flush()

    async def flush(self) -> None:
        """Записать накопленный текст одной строкой журнала."""
        if not self._chunks:
            return
        text = ''.join(self._chunks)
        self._chunks.clear()
        self._size = 0
        self._pending_since = None
        await self._emit(self._factory.emit(EventKind.MESSAGE_DELTA, {'text': text}))

    def remaining(self) -> float | None:
        """Сколько секунд ждать до флаша по таймеру.

        `None` — писать нечего либо таймер выключен (`interval == 0`); `0.0` —
        флаш уже просрочен.
        """
        if not self._chunks or self._interval <= 0 or self._pending_since is None:
            return None
        return max(0.0, self._interval - (self._clock() - self._pending_since))


async def _flush_tail(deltas: _DeltaBuffer, reason: _StopReason) -> None:
    """Записать хвост дельт перед управляемой остановкой чтения потока.

    Для `LOST`/`DELETED` не пишем: попытка уже не владеет запуском, и запись
    отклонит lease. Терминал при остановке не выбрасывается (это решает
    вызывающий цикл), поэтому хвост доходит до журнала раньше него.
    """
    if reason in {_StopReason.CANCELLED, _StopReason.STEER, _StopReason.SHUTDOWN}:
        await deltas.flush()


class WorkerExecutionMixin:
    """Исполнение одного запуска; состояние и финал предоставляет `RunWorker`.

    Миксин ожидает атрибуты, которые выставляет `RunWorker.__init__`, и методы
    финализации из `WorkerFinalizeMixin`. Отдельный модуль отделяет протокол
    чтения потока от оркестрации слотов и записи терминального статуса.
    """

    _runs: RunCoordinator
    _executor: RunExecutorPort
    _resumer: RunResumerPort
    worker_id: str
    _delta_flush_chars: int
    _delta_flush_interval: float
    _mcp_credentials: MCPRunCredentialPort | None
    _proposals: ProposalRepositoryPort | None
    _id_factory: Callable[[], str]
    _run_messages: RunMessageQueuePort | None

    async def _finish_deleted(self, record: RunRecord, factory: EventFactory) -> None:
        """Зафиксировать остановку запуска удалённого аккаунта (реализация — в `WorkerFinalizeMixin`)."""
        raise NotImplementedError

    async def _user_deleted(self, user_id: str) -> bool:
        """Проверить tombstone удаления аккаунта (реализация — в `WorkerFinalizeMixin`)."""
        raise NotImplementedError

    async def _finish(
        self,
        record: RunRecord,
        factory: EventFactory,
        terminal: dict[str, Any],
    ) -> None:
        """Зафиксировать терминальный статус (реализация — в `WorkerFinalizeMixin`)."""
        raise NotImplementedError

    async def _finish_failed(self, record: RunRecord, factory: EventFactory, code: str, message: str) -> None:
        """Завершить запуск типизированной ошибкой (реализация — в `WorkerFinalizeMixin`)."""
        raise NotImplementedError

    async def process(  # noqa: C901, PLR0915 - диспетчер checkpoint/HITL/input
        self, record: RunRecord, *, stop: asyncio.Event | None = None
    ) -> None:
        """Исполнить (или возобновить) один захваченный запуск.

        Побочные эффекты: ведёт heartbeat lease, пишет события и терминальный
        статус через `RunCoordinator`, загружает и сразу очищает кратковременные
        ключи запуска; при остановке worker'а оставляет запуск `running` до
        reconcile.

        Args:
            record: Запись, возвращённая `claim` (владелец lease).
            stop: Событие остановки worker'а; чтение потока прерывается, запуск
                остаётся `running` до reconcile (не подменяется на `cancelled`).

        Raises:
            Exception: Сбой чтения `last_seq` или проверки удаления до входа в
                защищённый блок, а также сбой финализации пробрасываются.
            GraphBubbleUp/GraphInterrupt/GraphDrained: Контрольный поток
                (`CONTROL_FLOW_EXCEPTIONS`) не превращается в `failed` и
                поднимается вызывающему циклу.
        """
        run_id = record.run_id
        try:
            # `app.runs.last_seq` может отставать после падения между append и touch;
            # фактический максимум берём из журнала.
            start_seq = await self._runs.last_seq(run_id) + 1
        except Exception as exc:  # сбой чтения не должен теряться
            _log.error(
                'не удалось прочитать last_seq запуска',
                extra={
                    'run_id': run_id,
                    'worker_id': self.worker_id,
                    'attempt': record.attempt,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            raise
        factory = EventFactory(
            run_id=run_id,
            conversation_id=record.conversation_id,
            id_factory=self._id_factory,
            start_seq=start_seq,
        )
        if await self._user_deleted(record.user_id):
            # Новый или повторно захваченный запуск удалённого аккаунта не
            # доходит до графа, инструментов и загрузки ключей.
            await self._finish_deleted(record, factory)
            return
        lost = asyncio.Event()
        cancelled = asyncio.Event()
        deleted = asyncio.Event()
        steer = asyncio.Event()
        heartbeat = asyncio.create_task(
            self._heartbeat_loop(run_id, record.user_id, record.attempt, lost, cancelled, deleted, steer)
        )
        secrets = await self._load_mcp_credentials(record)
        provider_api_key = _provider_key(secrets, record.provider)
        request: RunRequest | None = None
        try:
            checkpoint_resume = bool((record.resume_payload or {}).get(CHECKPOINT_RESUME_MARKER))
            if checkpoint_resume:
                await self._record(
                    factory.emit(EventKind.RUN_STATUS, {'status': RunStatus.RUNNING.value, 'resumed': True}),
                    lease=self._lease(record),
                )
                await self._record_approval_resolved(record, factory)
                request = RunRequest(
                    agent_id=record.agent_id,
                    prompt='',
                    user_id=record.user_id,
                    conversation_id=record.conversation_id,
                    thread_id=record.thread_id,
                    run_id=run_id,
                    provider=record.provider,
                    model=record.model,
                    reasoning=record.reasoning,
                    goal_id=record.goal_id,
                    execution_class=record.execution_class,
                    provider_api_key=provider_api_key,
                    resume_from_checkpoint=True,
                )
                stream = self._executor.stream(request)
            elif record.resume_payload is not None:
                await self._record(
                    factory.emit(EventKind.RUN_STATUS, {'status': RunStatus.RUNNING.value, 'resumed': True}),
                    lease=self._lease(record),
                )
                await self._record_approval_resolved(record, factory)
                prior_usage, elapsed_before = resume_budget(record.resume_payload, run_id=record.run_id)
                # `Command(resume=...)` применяется на первом шаге чтения потока.
                # Прерывать поток до первого события нельзя: отмена до записи
                # resume-значения вернула бы тот же interrupt и повторную карточку.
                request = RunRequest(
                    agent_id=record.agent_id,
                    prompt='',
                    user_id=record.user_id,
                    conversation_id=record.conversation_id,
                    thread_id=record.thread_id,
                    run_id=run_id,
                    provider=record.provider,
                    model=record.model,
                    reasoning=record.reasoning,
                    goal_id=record.goal_id,
                    execution_class=record.execution_class,
                    provider_api_key=provider_api_key,
                    resume_from_checkpoint=True,
                )
                stream = self._resumer.resume(
                    ResumeRequest(
                        run_id=run_id,
                        agent_id=record.agent_id,
                        user_id=record.user_id,
                        thread_id=record.thread_id,
                        conversation_id=record.conversation_id,
                        decisions=_resume_decisions(record.resume_payload),
                        prior_usage=prior_usage,
                        elapsed_before_sec=elapsed_before,
                        provider=record.provider,
                        model=record.model,
                        reasoning=record.reasoning,
                        goal_id=record.goal_id,
                        execution_class=record.execution_class,
                        provider_api_key=provider_api_key,
                    )
                )
            else:
                prompt = await self._runs.input_for(run_id)
                if not prompt:
                    await self._finish_failed(
                        record,
                        factory,
                        'input_missing',
                        'Входной ход запуска недоступен. Повторите запрос.',
                    )
                    return
                await self._record(
                    factory.emit(
                        EventKind.RUN_ACCEPTED,
                        {'status': RunStatus.ACCEPTED.value, 'agent_id': record.agent_id},
                    ),
                    lease=self._lease(record),
                )
                request = RunRequest(
                    agent_id=record.agent_id,
                    prompt=prompt,
                    user_id=record.user_id,
                    conversation_id=record.conversation_id,
                    thread_id=record.thread_id,
                    run_id=run_id,
                    provider=record.provider,
                    model=record.model,
                    reasoning=record.reasoning,
                    goal_id=record.goal_id,
                    execution_class=record.execution_class,
                    provider_api_key=provider_api_key,
                )
                stream = self._executor.stream(request)

            reason = await self._consume_with_queue(
                record,
                factory,
                request,
                stream,
                lost,
                cancelled,
                deleted,
                stop=stop,
                steer=steer,
                grace=record.resume_payload is not None,
            )
            if reason is _StopReason.DELETED:
                await self._finish_deleted(record, factory)
            elif reason is _StopReason.CANCELLED:
                await self._finish(
                    record,
                    factory,
                    {
                        'status': RunStatus.CANCELLED.value,
                        'error': {'code': 'cancelled', 'message': CANCELLED_MESSAGE},
                    },
                )
        except ApplicationError as exc:
            _log.warning('исполнение запуска отклонено', extra={'run_id': run_id, 'code': exc.code})
            await self._finish(
                record,
                factory,
                terminal_payload(RunStatus.FAILED, exc.code, exc.message, details=exc.details),
            )
        except Exception as exc:
            if type(exc).__name__ in CONTROL_FLOW_EXCEPTIONS:
                raise
            _log.error(
                'сбой исполнения запуска в worker-е',
                extra={'run_id': run_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._finish_failed(record, factory, 'internal', INTERNAL_ERROR_MESSAGE)
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat

    async def _consume_with_queue(  # noqa: PLR0913 - протокол потока и очереди
        self,
        record: RunRecord,
        factory: EventFactory,
        request: RunRequest | None,
        stream: AsyncIterator[RuntimeEvent],
        lost: asyncio.Event,
        cancelled: asyncio.Event,
        deleted: asyncio.Event,
        *,
        stop: asyncio.Event | None,
        steer: asyncio.Event,
        grace: bool = False,
    ) -> _StopReason | None:
        """Читать поток и при `steer` вливать очередь без остановки инструментов.

        Инструмент не прерывается: `_consume` откладывает остановку до его
        результата, поэтому side effects не повторяются на resume. `grace`
        запрещает прерывать поток до первого события графа — так
        HITL-resume успевает применить `Command(resume=...)` до остановки.

        Доставку выполняет только владелец текущей попытки: без живого lease
        сообщения не вливаются и флаг не снимается. Пустая очередь при `steer`
        (middleware уже доставил сообщения) не прерывает ход: флаг снимается,
        сегмент считается исчерпанным, а `run.status{steering}` не пишется.

        Returns:
            Причину остановки либо `None`, если запуск завершён.
        """
        # Способность «влить очередь» объявлена отдельным протоколом: строковая
        # проба `inject_messages` пропускала бы переименование молча.
        steering: RunSteeringPort | None = self._executor if isinstance(self._executor, RunSteeringPort) else None
        can_steer = request is not None and self._run_messages is not None and steering is not None
        reason = await self._consume(
            record,
            factory,
            stream,
            lost,
            cancelled,
            deleted,
            shutdown=stop,
            steer=steer if can_steer else None,
            grace=grace,
        )
        steered = 0
        while reason is _StopReason.STEER and request is not None:
            if not await self._runs.heartbeat(record.run_id, worker_id=self.worker_id, attempt=record.attempt):
                # Флаг мог прийти до перехвата запуска другой попыткой: доставка
                # и снятие флага — записи владельца, а не наблюдателя.
                _log.warning(
                    'немедленная доставка отменена: попытка больше не владеет запуском',
                    extra={'run_id': record.run_id, 'attempt': record.attempt},
                )
                return _StopReason.LOST
            if steered >= MAX_STEER_SEGMENTS:
                _log.warning(
                    'лимит немедленной доставки исчерпан',
                    extra={'run_id': record.run_id, 'steered': steered},
                )
                await self._runs.clear_steer(record.run_id, lease=self._lease(record))
                await self._finish_failed(
                    record,
                    factory,
                    'steer_limit',
                    'Слишком много прерываний подряд: продолжите без очереди.',
                )
                return None
            pending = (
                await self._run_messages.list_pending(record.run_id, limit=MAX_QUEUED_MESSAGES)
                if self._run_messages is not None
                else ()
            )
            delivered = False
            if pending and self._run_messages is not None and steering is not None:
                await steering.inject_messages(
                    request,
                    messages=tuple((message.message_id, message.content) for message in pending),
                )
                await self._run_messages.mark_delivered(
                    [message.message_id for message in pending],
                    now=datetime.now(tz=UTC),
                )
                delivered = True
            await self._runs.clear_steer(record.run_id, lease=self._lease(record))
            # Локальный флаг снимаем вместе с durable: иначе следующий поток
            # сразу же снова «остановится» на уже обработанной доставке.
            steer.clear()
            if delivered:
                await self._record(
                    factory.emit(EventKind.RUN_STATUS, {'status': RunStatus.RUNNING.value, 'steering': True}),
                    lease=self._lease(record),
                )
            else:
                # Очередь уже влита middleware: прерывать ход нечем, а статус
                # `steering` заставил бы UI сбросить недописанный ответ.
                _log.info(
                    'немедленная доставка без новых сообщений: ход продолжен',
                    extra={'run_id': record.run_id, 'steered': steered},
                )
            request = replace(request, prompt='', resume_from_checkpoint=True)
            stream = self._executor.stream(request)
            steered += 1
            reason = await self._consume(
                record,
                factory,
                stream,
                lost,
                cancelled,
                deleted,
                shutdown=stop,
                steer=steer,
            )
        return reason

    async def _consume(  # noqa: C901, PLR0911, PLR0912, PLR0913, PLR0915 - линейный протокол потока/отмены/дельт
        self,
        record: RunRecord,
        factory: EventFactory,
        stream: AsyncIterator[RuntimeEvent],
        lost: asyncio.Event,
        cancelled: asyncio.Event,
        deleted: asyncio.Event | None = None,
        *,
        shutdown: asyncio.Event | None = None,
        steer: asyncio.Event | None = None,
        grace: bool = False,
    ) -> _StopReason | None:
        """Прочитать поток рантайма.

        Флаг `steer` просит немедленную доставку, но инструмент не прерывается:
        при активном tool call остановка откладывается до его результата.
        `grace` откладывает остановку до первого события графа: resume-команда
        должна быть применена и сохранена в checkpoint раньше отмены чтения.

        Returns:
            `_StopReason` при остановке (lease/cancel/deleted/shutdown/steer) либо
            `None`, если поток завершился и финальный статус уже зафиксирован.
        """
        terminal: dict[str, Any] | None = None
        final_text = ''
        deltas = _DeltaBuffer(
            factory=factory,
            threshold=self._delta_flush_chars,
            interval=self._delta_flush_interval,
            emitter=partial(self._record, lease=self._lease(record)),
        )
        shutdown_event = shutdown or asyncio.Event()
        deleted_event = deleted if deleted is not None else asyncio.Event()
        tool_inflight = 0
        steer_deferred = False
        progressed = not grace

        def _new_stop(*, with_steer: bool) -> asyncio.Task[_StopReason]:
            return asyncio.create_task(
                _wait_for_stop(lost, cancelled, deleted_event, shutdown_event, steer if with_steer else None)
            )

        stop = _new_stop(with_steer=steer is not None)
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=_PUMP_QUEUE_SIZE)

        async def _pump() -> None:
            # Весь поток читается одной задачей: `trace_context` привязывает и
            # снимает OTel-контекст, а токен нельзя снимать из чужого Context.
            # Чтение по одному `anext` в разных задачах роняло HITL-resume.
            try:
                async with _closing(stream):
                    async for event in stream:
                        await queue.put(('event', event))
                await queue.put(('done', None))
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001 - исключение поднимает потребитель
                await queue.put(('error', exc))

        pump = asyncio.create_task(_pump())
        get_event: asyncio.Task[tuple[str, Any]] | None = None
        try:
            while True:
                if stop.done():
                    reason = stop.result()
                    if reason is _StopReason.STEER and (tool_inflight > 0 or not progressed):
                        # Инструмент не прерываем: дождёмся его результата,
                        # иначе side effect выполнится повторно на resume.
                        steer_deferred = True
                        with suppress(asyncio.CancelledError):
                            stop.cancel()
                            await stop
                        stop = _new_stop(with_steer=False)
                    elif reason in {_StopReason.SHUTDOWN, _StopReason.STEER} and terminal is not None:
                        # Терминал уже получен: остановка не должна его выбрасывать.
                        break
                    else:
                        reason = _stop_reason(reason, lost, deleted_event, cancelled)
                        await _flush_tail(deltas, reason)
                        _log_stop(record.run_id, reason)
                        return reason
                if (
                    steer_deferred
                    and steer is not None
                    and steer.is_set()
                    and tool_inflight == 0
                    and progressed
                    and terminal is None
                ):
                    reason = _stop_reason(_StopReason.STEER, lost, deleted_event, cancelled)
                    await _flush_tail(deltas, reason)
                    _log_stop(record.run_id, reason)
                    return reason
                if get_event is None:
                    get_event = asyncio.create_task(queue.get())
                done, _pending = await asyncio.wait(
                    {get_event, stop},
                    timeout=deltas.remaining(),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    # Таймер истёк раньше события: пишет та же задача, поэтому
                    # `seq` и порядок «дельта → tool.start» не ломаются.
                    await deltas.flush()
                    continue
                if stop.done() and not get_event.done():
                    reason = stop.result()
                    if reason is _StopReason.STEER and (tool_inflight > 0 or not progressed):
                        steer_deferred = True
                        with suppress(asyncio.CancelledError):
                            stop.cancel()
                            await stop
                        stop = _new_stop(with_steer=False)
                        continue
                    if reason in {_StopReason.SHUTDOWN, _StopReason.STEER} and terminal is not None:
                        # Терминал уже получен: «отправить сейчас» не отменяет финал.
                        break
                    reason = _stop_reason(reason, lost, deleted_event, cancelled)
                    await _flush_tail(deltas, reason)
                    _log_stop(record.run_id, reason)
                    return reason
                kind, payload = get_event.result()
                get_event = None
                if kind == 'done':
                    break
                if kind == 'error':
                    raise payload
                event = payload
                if event.kind not in {EventKind.RUN_ACCEPTED, EventKind.RUN_STATUS}:
                    progressed = True
                if event.kind is EventKind.RUN_TERMINAL:
                    terminal = dict(event.payload)
                    continue
                if event.kind is EventKind.MESSAGE_DELTA:
                    await deltas.push(str(event.payload.get('text') or ''))
                    continue
                await deltas.flush()
                if event.kind is EventKind.MESSAGE_FINAL:
                    final_text = str(event.payload.get('text') or '')
                if event.kind is EventKind.TOOL_START:
                    tool_inflight += 1
                elif event.kind in {EventKind.TOOL_RESULT, EventKind.TOOL_ERROR}:
                    tool_inflight = max(0, tool_inflight - 1)
                await self._record(factory.emit(event.kind, event.payload), lease=self._lease(record))
        finally:
            if get_event is not None:
                get_event.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await get_event
            pump.cancel()
            with suppress(asyncio.CancelledError):
                await pump
            stop.cancel()
            with suppress(asyncio.CancelledError):
                await stop
        ownership = _ownership_stop(lost, deleted_event, cancelled)
        if ownership is not None:
            await _flush_tail(deltas, ownership)
            return ownership
        if steer is not None and steer.is_set() and terminal is None:
            await _flush_tail(deltas, _StopReason.STEER)
            return _StopReason.STEER
        # Если поток успел отдать терминальное событие, остановка worker'а не
        # должна выбрасывать уже полученный результат: финализируем его.
        if shutdown_event.is_set() and terminal is None:
            await _flush_tail(deltas, _StopReason.SHUTDOWN)
            return _StopReason.SHUTDOWN
        await deltas.flush()
        # Перед фиксацией результата убеждаемся, что lease всё ещё наш: иначе
        # журнал мог бы сказать `completed`, а запуск уже стал `interrupted`.
        if not await self._runs.heartbeat(record.run_id, worker_id=self.worker_id, attempt=record.attempt):
            _log.warning('lease запуска потерян перед фиксацией результата', extra={'run_id': record.run_id})
            return _StopReason.LOST
        if terminal is None:
            await self._finish_failed(
                record,
                factory,
                'runtime_contract',
                'Исполнение завершилось без терминального статуса.',
            )
            return None
        if final_text:
            terminal.setdefault('final_text', final_text)
        await self._finish(record, factory, terminal)
        return None

    async def _record_approval_resolved(self, record: RunRecord, factory: EventFactory) -> None:
        """Записать журнальную квитанцию решений HITL на resume владельца lease.

        До HITL-паузы run не держит lease, а частично решённый batch не
        резюмится — поэтому момент resume и есть точка, где квитанция
        честно отражает полное решение. Повтор после падения worker'а
        отсекается по уже записанному batch'у.
        """
        payload = await self._approval_resolved_payload(record)
        if payload is None:
            return
        if await self._approval_receipt_recorded(record.run_id, payload['proposal_ids']):
            return
        await self._record(factory.emit(EventKind.APPROVAL_RESOLVED, payload), lease=self._lease(record))

    async def _approval_resolved_payload(self, record: RunRecord) -> dict[str, Any] | None:
        """Собрать payload квитанции по последнему полностью решённому batch'у."""
        resume = record.resume_payload or {}
        raw_decisions = resume.get('decisions')
        if not isinstance(raw_decisions, list) or not raw_decisions:
            return None
        if self._proposals is None:
            _log.debug(
                'квитанция HITL не записана: хранилище предложений не подключено',
                extra={'run_id': record.run_id},
            )
            return None
        from src.application.approvals.dto import ProposalStatus  # noqa: PLC0415 - нужен только на resume HITL

        proposals = await self._proposals.list_by_run(run_id=record.run_id)
        decided_statuses = {ProposalStatus.APPROVED, ProposalStatus.REJECTED}
        decided = [item for item in proposals if item.status in decided_statuses]
        if not decided:
            return None
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        latest = max(
            decided,
            key=lambda item: (item.decided_at is not None, item.decided_at or epoch, item.action_index),
        )
        batch = (
            await self._proposals.list_by_batch(run_id=record.run_id, batch_id=latest.batch_id)
            if latest.batch_id
            else (latest,)
        )
        proposal_ids = [item.proposal_id for item in batch]
        stored = await self._proposals.get_decisions(proposal_ids)
        decisions = {
            pid: stored[pid].decision
            for pid in proposal_ids
            if pid in stored and stored[pid].decision in {'approve', 'reject'}
        }
        if not proposal_ids or len(decisions) != len(proposal_ids):
            _log.warning(
                'частично решённый batch не получает квитанцию approval.resolved',
                extra={
                    'run_id': record.run_id,
                    'proposals': len(proposal_ids),
                    'decided': len(decisions),
                },
            )
            return None
        return {'proposal_ids': proposal_ids, 'decisions': decisions, 'agent_id': record.agent_id}

    async def _approval_receipt_recorded(self, run_id: str, proposal_ids: list[str]) -> bool:
        """Проверить, что квитанция этого batch'а уже есть в журнале."""
        try:
            events = await self._runs.events_after(run_id, after_seq=-1, limit=500)
        except Exception as exc:  # noqa: BLE001 - сбой чтения не отменяет запись квитанции
            _log.warning(
                'журнал запуска не прочитан перед квитанцией HITL',
                extra={'run_id': run_id, 'error_type': type(exc).__name__},
            )
            return False
        return any(
            event.kind is EventKind.APPROVAL_RESOLVED and list(event.payload.get('proposal_ids') or []) == proposal_ids
            for event in events
        )

    async def _load_mcp_credentials(self, record: RunRecord) -> dict[str, str]:
        """Загрузить кратковременные ключи запуска и сразу очистить их в `app.run_inputs`.

        Возвращает копию секретов, чтобы исполнитель взял ключ провайдера, пока
        worker не удалил строку из БД.
        """
        secrets: dict[str, str] = {}
        try:
            secrets = await self._runs.secrets_for(record.run_id)
            # `llm:<провайдер>` — ключ модели, а не MCP-сервер: в store серверов
            # он был бы «неизвестным токеном» и мог быть отдан по имени сервера.
            mcp_secrets = {key: value for key, value in secrets.items() if not key.startswith('llm:')}
            if mcp_secrets and self._mcp_credentials is not None:
                await self._mcp_credentials.load_run(
                    user_id=record.user_id,
                    run_id=record.run_id,
                    secrets=mcp_secrets,
                )
        except Exception as exc:  # noqa: BLE001 - ключи не должны блокировать запуск
            _log.warning(
                'не удалось загрузить ключи запуска',
                extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
            )
        finally:
            # Очистка входа не зависит от успеха загрузки: ключ не должен
            # оставаться в БД до reconcile/finalize.
            await self._runs.drop_secrets(record.run_id)
        return secrets

    def _lease(self, record: RunRecord) -> RunLease:
        """Собрать право записи текущей попытки запуска."""
        return RunLease(run_id=record.run_id, worker_id=self.worker_id, attempt=record.attempt)

    async def _record(self, envelope: EventEnvelope, *, lease: RunLease) -> None:
        """Записать событие в журнал запуска от имени текущей попытки."""
        accepted = await self._runs.record(RunEventRecord.from_envelope(envelope), lease=lease)
        if accepted < 0:
            _log.warning(
                'событие отклонено: попытка больше не владеет запуском',
                extra={'run_id': lease.run_id, 'attempt': lease.attempt},
            )

    async def _heartbeat_loop(
        self,
        run_id: str,
        user_id: str,
        attempt: int,
        lost: asyncio.Event,
        cancelled: asyncio.Event,
        deleted: asyncio.Event,
        steer: asyncio.Event,
    ) -> None:
        """Продлевать lease и проверять durable-флаги отмены, удаления и доставки."""
        interval = max(0.05, self._runs.lease_seconds / 3)
        last_ok = time.monotonic()
        while True:
            await asyncio.sleep(interval)
            try:
                alive = await self._runs.heartbeat(run_id, worker_id=self.worker_id, attempt=attempt)
            except Exception as exc:  # noqa: BLE001 - транзиентный сбой БД не равен потере lease
                failed_for = time.monotonic() - last_ok
                if failed_for >= self._runs.lease_seconds:
                    # Дольше lease не подтверждали владение: другой worker уже мог
                    # сделать reconcile, поэтому чтение и side effects пора остановить.
                    _log.warning(
                        'lease не подтверждён дольше срока, исполнение остановлено',
                        extra={
                            'run_id': run_id,
                            'failed_for': round(failed_for, 3),
                            'error_type': type(exc).__name__,
                        },
                    )
                    lost.set()
                    return
                _log.warning(
                    'не удалось продлить lease',
                    extra={'run_id': run_id, 'error_type': type(exc).__name__},
                )
                continue
            if not alive:
                lost.set()
                return
            last_ok = time.monotonic()
            if await self._user_deleted(user_id):
                # Удаление аккаунта остановило доступ: следующий шаг графа и
                # инструменты не должны выполняться от имени удалённого пользователя.
                deleted.set()
                return
            try:
                cancel_requested = await self._runs.is_cancel_requested(run_id)
            except Exception as exc:  # noqa: BLE001 - проверим флаг на следующем тике
                _log.warning(
                    'не удалось проверить флаг отмены',
                    extra={'run_id': run_id, 'error_type': type(exc).__name__},
                )
                continue
            if cancel_requested:
                cancelled.set()
                return
            try:
                steer_requested = await self._runs.is_steer_requested(run_id)
            except Exception as exc:  # noqa: BLE001 - проверим флаг на следующем тике
                _log.warning(
                    'не удалось проверить флаг немедленной доставки',
                    extra={'run_id': run_id, 'error_type': type(exc).__name__},
                )
                continue
            if steer_requested:
                # Цикл продолжается: lease нужно продлевать и во время resume.
                steer.set()


__all__ = ['WorkerExecutionMixin']
