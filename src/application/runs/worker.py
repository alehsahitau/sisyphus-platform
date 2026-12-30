"""Durable worker: claim → execute/resume → heartbeat → терминальный статус.

Почему отдельный сценарий, а не код в UI: запуск должен переживать закрытую вкладку
и рестарт процесса. Worker — единственный писатель событий в durable-режиме, поэтому
у UI остаётся один путь доставки: чтение `app.run_events` по курсору.

Протокол одного запуска:
    1. `claim()` — атомарно захватить запуск по lease (чужой живой lease не отбирается);
    2. heartbeat в фоне продлевает lease; потеря lease останавливает обработку;
    3. вход берётся из `app.run_inputs`, либо (если есть `resume_payload`) вызывается
       `resume()` с решениями HITL;
    4. каждое событие пишется в журнал с монотонным `seq`; дельты батчируются;
    5. терминальный статус фиксируется `finish()`, вход удаляется (privacy minimization).

`RunWorker` владеет циклом claim/reconcile и слотами; протокол чтения потока
вынесен в `WorkerExecutionMixin`, запись терминального статуса и истории —
в `WorkerFinalizeMixin`. Модуль зависит только от портов прикладного слоя и не
знает про UI-фреймворк.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.conversations.visibility import BACKGROUND_EXECUTION_CLASSES
from src.application.runs.policy import (
    CANCELLED_MESSAGE,
    DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC,
    INTERNAL_ERROR_MESSAGE,
)
from src.application.runs.terminal_hooks import CompositeRunTerminalHook
from src.application.runs.worker_execution import WorkerExecutionMixin
from src.application.runs.worker_finalize import WorkerFinalizeMixin

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from src.application.approvals.ports import ProposalRepositoryPort
    from src.application.autonomy.hitl import AutonomyHitlService
    from src.application.conversations.history import ConversationHistoryService
    from src.application.identity.ports import DeletionTombstonePort
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import RunMessageQueuePort
    from src.application.runs.terminal_hooks import RunTerminalHookPort
    from src.application.shared.observability import TraceContextFactory
    from src.application.shared.ports import RunExecutorPort, RunResumerPort
    from src.application.speculative_fork.adjudicator_service import ForkAdjudicatorService
    from src.application.speculative_fork.advisor import ForkAdvisorService

_log = logging.getLogger(__name__)

#: Возраст осиротевшего входа терминального запуска, после которого он вычищается батчем.
STALE_INPUT_TTL = timedelta(hours=1)

#: Размер накопленной дельты, после которого она уходит в журнал одной записью.
DEFAULT_DELTA_FLUSH_CHARS = 64

#: Потолок паузы между записями накопленной дельты, миллисекунды.
DEFAULT_DELTA_FLUSH_MS = 100.0


class RunWorker(WorkerFinalizeMixin, WorkerExecutionMixin):
    """Исполнять durable-запуски в пределах `max_concurrent_runs` слотов.

    Attributes:
        worker_id: Идентификатор процесса-исполнителя (виден в `app.runs.leased_by`).
    """

    def __init__(  # noqa: PLR0913 - конфигурация worker'а задаётся явно
        self,
        *,
        runs: RunCoordinator,
        executor: RunExecutorPort,
        resumer: RunResumerPort,
        worker_id: str,
        poll_interval: float = 1.0,
        claim_batch: int = 5,
        max_concurrent_runs: int = 1,
        max_active_runs_per_user: int | None = None,
        max_running_subagent: int | None = None,
        background_worker_slots: int = 2,
        background_age_boost_after_sec: float = DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC,
        drain_timeout: float = 0.0,
        delta_flush_chars: int = DEFAULT_DELTA_FLUSH_CHARS,
        delta_flush_interval: float = DEFAULT_DELTA_FLUSH_MS / 1000.0,
        proposals: ProposalRepositoryPort | None = None,
        history: ConversationHistoryService | None = None,
        expire_stale: Callable[[], Awaitable[int]] | None = None,
        sweep_deleted: Callable[[], Awaitable[int]] | None = None,
        sweep_subagent_tasks: Callable[[], Awaitable[int]] | None = None,
        tombstones: DeletionTombstonePort | None = None,
        terminal_hooks: Sequence[RunTerminalHookPort] = (),
        reconcile_goals: Callable[[], Awaitable[int]] | None = None,
        flush_tracing: Callable[[], object] | None = None,
        id_factory: Callable[[], str] | None = None,
        run_messages: RunMessageQueuePort | None = None,
        trace_context: TraceContextFactory | None = None,
        trace_id_provider: Callable[[], str | None] | None = None,
        autonomy: AutonomyHitlService | None = None,
        fork_advisor: ForkAdvisorService | None = None,
        fork_adjudicator: ForkAdjudicatorService | None = None,
    ) -> None:
        """Собрать worker.

        Args:
            runs: Координатор durable-состояния (claim/lease/журнал).
            executor: Порт исполнения нового хода.
            resumer: Порт возобновления после решения HITL.
            worker_id: Идентификатор процесса (обязателен и стабилен на процесс).
            poll_interval: Пауза между опросами, когда очередь пуста.
            claim_batch: Сколько кандидатов запрашивать за один тик.
            max_concurrent_runs: Сколько запусков исполнять одновременно.
            max_active_runs_per_user: Сколько не-фоновых запусков одного пользователя
                могут быть `running` одновременно; остальные ждут в `accepted`.
            max_running_subagent: Глобальная квота одновременно `running` фоновых
                запусков `subagent`; `None` — без квоты.
            background_worker_slots: Сколько слотов worker'а может занимать фон;
                при одном слоте фон исполняется только без интерактивной работы.
            background_age_boost_after_sec: Порог aging фоновых кандидатов.
            drain_timeout: Сколько секунд ждать активные запуски после SIGTERM.
            delta_flush_chars: Порог батчирования `message.delta` перед записью в журнал.
            delta_flush_interval: Потолок паузы между записями дельт, секунды;
                `0` — только порог символов.
            proposals: Хранилище proposals (гасятся при отмене/сбое запуска).
            history: Запись истории разговора (при `None` история не ведётся).
            expire_stale: Периодическая очистка proposals (TTL/терминальные запуски).
            sweep_deleted: Идемпотентная очистка запоздалых графовых строк удалённых
                аккаунтов; вызывается в том же maintenance-тике.
            sweep_subagent_tasks: Sweep жизненного цикла фоновых задач саб-агентов
                (settle/dispatch/истечение/пробуждение/очистка удалённых разговоров).
            tombstones: Durable-признак удалённого аккаунта: claim без исполнения
                графа и кооперативная остановка активного запуска.
            terminal_hooks: Хуки реакции на терминальный статус запуска
                (прогресс цели, исследовательские задачи); вызываются независимо.
            reconcile_goals: Сверка целей без активного запуска.
            flush_tracing: Хук отправки трейсов после фиксации терминального
                статуса; вызывается синхронно и не должен блокировать, иначе
                финализация ждёт сеть. `None` — трейсы не отправляются.
            id_factory: Генератор `event_id` (детерминизм в тестах).
            run_messages: Очередь сообщений внутри запуска: доставка
                в контекст без остановки и «отправить сейчас».
            trace_context: Фабрика спана/лог-контекста запуска; `None` —
                наблюдаемость выключена, исполнение продолжается.
            trace_id_provider: Источник trace_id активного спана (из composition
                root); `None` — trace id не записывается.
            autonomy: Авто-резолв не-P0 HITL после фиксации `awaiting_decision`;
                `None` — слой выключен.
            fork_advisor: Советник ветвления после завершённого обычного хода;
                `None` — слой выключен.
            fork_adjudicator: Арбитр спекулятивных веток на терминальном статусе;
                `None` — слой выключен.
        """
        if not worker_id.strip():
            raise ValueError('worker_id обязателен: lease должен быть именованным')
        self._runs = runs
        self._executor = executor
        self._resumer = resumer
        self.worker_id = worker_id.strip()
        self._terminal_hooks = CompositeRunTerminalHook(terminal_hooks)
        self._reconcile_goals = reconcile_goals
        self._poll_interval = max(0.01, poll_interval)
        self._claim_batch = max(1, claim_batch)
        self._max_concurrent_runs = max(1, max_concurrent_runs)
        self._max_active_runs_per_user = (
            max_active_runs_per_user if max_active_runs_per_user and max_active_runs_per_user > 0 else None
        )
        self._max_running_subagent = max_running_subagent if max_running_subagent and max_running_subagent > 0 else None
        # Ненулевая фоновая квота при любом числе слотов: даже в 1-слотовом
        # worker'е фон допустим, когда интерактивной работы нет.
        self._background_worker_slots = max(1, int(background_worker_slots))
        self._background_age_boost_after_sec = max(0.0, float(background_age_boost_after_sec))
        self._active_background_tasks: set[asyncio.Task[None]] = set()
        #: Бюджет фоновых кандидатов на один вызов `_claim_candidates` (слоты worker'а).
        self._background_candidate_budget: int | None = None
        self._drain_timeout = max(0.0, drain_timeout)
        self._delta_flush_chars = max(1, delta_flush_chars)
        self._delta_flush_interval = max(0.0, delta_flush_interval)
        self._proposals = proposals
        self._history = history
        self._expire_stale = expire_stale
        self._sweep_deleted = sweep_deleted
        self._sweep_subagent_tasks = sweep_subagent_tasks
        self._tombstones = tombstones
        self._flush_tracing = flush_tracing
        self._id_factory = id_factory or (lambda: uuid4().hex)
        self._run_messages = run_messages
        self._trace_context = trace_context
        self._trace_id_provider = trace_id_provider or (lambda: None)
        self._autonomy = autonomy
        self._fork_advisor = fork_advisor
        self._fork_adjudicator = fork_adjudicator
        # Периодический reconcile: `running` с истёкшим lease становится `interrupted`
        # (автоматического переисполнения нет).
        self._reconcile_interval = max(self._runs.lease_seconds, 5.0)
        self._last_reconcile = 0.0

    @property
    def poll_interval(self) -> float:
        """Пауза опроса очереди, секунды."""
        return self._poll_interval

    @property
    def max_concurrent_runs(self) -> int:
        """Сколько запусков исполнять одновременно."""
        return self._max_concurrent_runs

    @property
    def max_active_runs_per_user(self) -> int | None:
        """Лимит running не-фоновых запусков на пользователя."""
        return self._max_active_runs_per_user

    @property
    def max_running_subagent(self) -> int | None:
        """Глобальная квота одновременно running фоновых запусков."""
        return self._max_running_subagent

    @property
    def background_worker_slots(self) -> int:
        """Сколько слотов worker'а может занимать фон."""
        return self._background_worker_slots

    @property
    def background_age_boost_after_sec(self) -> float:
        """Порог aging фоновых кандидатов, секунды."""
        return self._background_age_boost_after_sec

    @property
    def reconcile_interval(self) -> float:
        """Интервал periodic sweep'ов, секунды."""
        return self._reconcile_interval

    async def maintenance_tick(self) -> None:
        """Выполнить общие maintenance-эффекты worker'а.

        Run reconcile остаётся у run-loop; этот метод — только общие
        maintenance-эффекты worker'а.
        """
        await self._sweep_common()

    async def _sweep_common(self) -> None:  # noqa: C901, PLR0912 - линейный набор независимых sweep'ов
        """Прогнать sweep'ы, которые нужны и maintenance-тику, и reconcile.

        Каждый sweep изолирован: сбой одного не отменяет остальные и не роняет
        worker. Порядок между независимыми sweep'ами не является контрактом.
        """
        if self._expire_stale is not None:
            try:
                await self._expire_stale()
            except Exception as exc:  # noqa: BLE001 - TTL-политика не должна ронять worker
                _log.warning('очистка proposals не удалась', extra={'error_type': type(exc).__name__})
        if self._sweep_subagent_tasks is not None:
            # Фоновые задачи: истина закрытия/пробуждения восстанавливается здесь,
            # terminal hook остаётся только ускорителем.
            try:
                swept_tasks = await self._sweep_subagent_tasks()
            except Exception as exc:  # noqa: BLE001 - sweep задач не должен ронять worker
                _log.warning('sweep фоновых задач не удался', extra={'error_type': type(exc).__name__})
            else:
                if swept_tasks:
                    _log.info('sweep фоновых задач обработал элементы', extra={'count': swept_tasks})
        if self._reconcile_goals is not None:
            try:
                stuck = await self._reconcile_goals()
            except Exception as exc:  # noqa: BLE001 - сверка не должна ронять worker
                _log.warning('сверка целей не удалась', extra={'error_type': type(exc).__name__})
            else:
                if stuck:
                    _log.info('цели без активного запуска приостановлены', extra={'count': stuck})
        if self._sweep_deleted is not None:
            # Запоздалые графовые строки удалённых аккаунтов: LangGraph не имеет FK
            # на app.users, поэтому worker обязан убрать их после отзыва.
            try:
                swept = await self._sweep_deleted()
            except Exception as exc:  # noqa: BLE001 - sweep не должен ронять worker
                _log.warning('sweep удалённых аккаунтов не удался', extra={'error_type': type(exc).__name__})
            else:
                if swept:
                    _log.info('запоздалые графовые строки удалённых аккаунтов удалены', extra={'count': swept})
        try:
            removed = await self._runs.delete_stale_inputs(
                cutoff=datetime.now(tz=UTC) - STALE_INPUT_TTL,
                limit=500,
            )
        except Exception as exc:  # noqa: BLE001 - очистка не должна ронять worker
            _log.warning('очистка протухших входов не удалась', extra={'error_type': type(exc).__name__})
        else:
            if removed:
                _log.warning('удалены протухшие входы запусков', extra={'count': removed})

    async def run_forever(self, stop: asyncio.Event) -> None:
        """Крутить цикл до `stop.set()`.

        Активные запуски живут в наборе задач, а не внутри одного `tick`: пока
        слот свободен, worker забирает следующий запуск, не дожидаясь завершения
        текущего. После `stop` новые claim прекращаются, активные получают
        `drain_timeout` секунд, затем чтение потока закрывается.

        Args:
            stop: Событие остановки (SIGINT/SIGTERM в entrypoint).
        """
        _log.info('durable worker запущен', extra={'worker_id': self.worker_id})
        active: set[asyncio.Task[None]] = set()
        hard_stop = asyncio.Event()
        try:
            while not stop.is_set():
                await self._reconcile_if_due()
                try:
                    await self._fill_slots(active, shutdown=hard_stop)
                except Exception as exc:  # noqa: BLE001 - транзиентный сбой БД не должен убивать worker
                    _log.error(
                        'тик worker-а завершился сбоем',
                        extra={'worker_id': self.worker_id, 'error_type': type(exc).__name__},
                        exc_info=True,
                    )
                if not active:
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=self._poll_interval)
                    except TimeoutError:
                        continue
                    continue
                done, _pending = await asyncio.wait(
                    active,
                    timeout=self._poll_interval,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    active.discard(task)
                    self._active_background_tasks.discard(task)
                    self._consume_task(task)
            await self._drain(active, hard_stop)
        finally:
            for task in active:
                task.cancel()
            if active:
                await asyncio.gather(*active, return_exceptions=True)
        _log.info('durable worker остановлен', extra={'worker_id': self.worker_id})

    def _trace_scope(
        self,
        *,
        run_id: str,
        conversation_id: str = '',
        user_id: str = '',
        attempt: int = 0,
        phase: str,
        trace_parent: str | None = None,
    ) -> contextlib.AbstractContextManager[None]:
        """Вернуть спан/лог-контекст запуска или пустой контекст без адаптера.

        `trace_parent` из `app.runs.trace_parent` переносит worker-спан в trace
        accept-спана UI; без него спан остаётся корневым.
        """
        factory: TraceContextFactory | None = getattr(self, '_trace_context', None)
        if factory is None:
            return contextlib.nullcontext()
        return factory(
            session_id=conversation_id,
            user_id=user_id,
            metadata={
                'run_id': run_id,
                'conversation_id': conversation_id,
                'worker_id': self.worker_id,
                'attempt': attempt,
                'phase': phase,
            },
            tags=['run', phase],
            trace_parent=trace_parent,
        )

    def run_scope(self, record: RunRecord, *, phase: str = 'execute') -> contextlib.AbstractContextManager[None]:
        """Вернуть спан/лог-контекст запуска для внешнего исполнителя."""
        return self._trace_scope(
            run_id=record.run_id,
            conversation_id=getattr(record, 'conversation_id', ''),
            user_id=getattr(record, 'user_id', ''),
            attempt=record.attempt,
            phase=phase,
            trace_parent=getattr(record, 'trace_parent', None),
        )

    async def _process_guarded(self, record: RunRecord, *, stop: asyncio.Event) -> None:
        """Выполнить запуск, не выпуская его сбой за пределы задачи.

        Исключение обязано попасть в журнал здесь: снаружи задачу забирают через
        `task.result()`, и без этой границы причина падения теряется.
        """
        with RunWorker._trace_scope(
            self,
            run_id=record.run_id,
            conversation_id=getattr(record, 'conversation_id', ''),
            user_id=getattr(record, 'user_id', ''),
            attempt=record.attempt,
            phase='execute',
            trace_parent=getattr(record, 'trace_parent', None),
        ):
            try:
                await self.process(record, stop=stop)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - задача не должна падать молча
                _log.error(
                    'запуск завершился сбоем worker-а',
                    extra={
                        'run_id': record.run_id,
                        'worker_id': self.worker_id,
                        'attempt': record.attempt,
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )

    def _consume_task(self, task: asyncio.Task[None]) -> None:
        """Забрать результат задачи, не теряя причину её падения."""
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 - последняя граница перед потерей причины
            name = task.get_name()
            _log.error(
                'задача запуска завершилась сбоем',
                extra={
                    'worker_id': self.worker_id,
                    'run_id': name[4:] if name.startswith('run:') else None,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )

    async def _claim_candidates(self, limit: int) -> list[str]:
        """Вернуть кандидатов на claim (точка расширения для scoped-worker'а)."""
        return await self._runs.claimable(
            limit=limit,
            max_active_per_user=self._max_active_runs_per_user,
            max_running_subagent=self._max_running_subagent,
            background_age_boost_after_sec=self._background_age_boost_after_sec,
            max_background_candidates=self._background_candidate_budget,
            prefer_foreground=self._max_concurrent_runs == 1,
        )

    async def _candidates_for_slots(self, limit: int, *, max_background: int | None) -> list[str]:
        """Запросить кандидатов с учётом слотов фона, не меняя hook-override."""
        previous = self._background_candidate_budget
        self._background_candidate_budget = max_background
        try:
            return await self._claim_candidates(limit)
        finally:
            self._background_candidate_budget = previous

    async def _claim_record(self, run_id: str) -> RunRecord | None:
        """Захватить кандидата с общими лимитами worker'а."""
        return await self._runs.claim(
            run_id,
            worker_id=self.worker_id,
            max_active_per_user=self._max_active_runs_per_user,
            max_running_subagent=self._max_running_subagent,
        )

    async def _classify_candidates(self, candidates: Sequence[str]) -> dict[str, RunRecord]:
        """Прочитать записи кандидатов, чтобы учесть фоновые слоты до claim."""
        if not candidates:
            return {}
        try:
            return await self._runs.get_many(candidates)
        except Exception as exc:  # noqa: BLE001 - классификация не должна блокировать claim
            _log.warning(
                'кандидаты claim не прочитаны для классификации фона',
                extra={'worker_id': self.worker_id, 'error_type': type(exc).__name__},
            )
            return {}

    @staticmethod
    def _is_background(record: RunRecord | None) -> bool:
        """Отличить фоновый `subagent` от интерактивного запуска."""
        return record is not None and record.execution_class in BACKGROUND_EXECUTION_CLASSES

    async def _fill_slots(
        self,
        active: set[asyncio.Task[None]],
        *,
        shutdown: asyncio.Event,
    ) -> None:
        """Забрать запуски, пока есть свободные слоты."""
        free = self._max_concurrent_runs - len(active)
        if free <= 0:
            return
        active_background = sum(1 for task in active if task in self._active_background_tasks)
        allowed_background = max(0, self._background_worker_slots - active_background)
        candidates = await self._candidates_for_slots(free, max_background=allowed_background)
        if not candidates:
            return
        records_by_id = await self._classify_candidates(candidates)
        claimed_background = 0
        for index, run_id in enumerate(candidates):
            if len(active) >= self._max_concurrent_runs:
                break
            candidate = records_by_id.get(run_id)
            if (
                self._is_background(candidate)
                and active_background + claimed_background >= self._background_worker_slots
            ):
                continue
            with self._trace_scope(run_id=run_id, phase='claim'):
                record = await self._claim_record(run_id)
            if record is None:
                continue
            is_background = self._is_background(record)
            if is_background:
                claimed_background += 1
                if any(
                    later in records_by_id and not self._is_background(records_by_id[later])
                    for later in candidates[index + 1 :]
                ):
                    _log.info(
                        'фон опередил интерактивный запуск в claim',
                        extra={
                            'code': 'interactive_preempted',
                            'worker_id': self.worker_id,
                            'run_id': record.run_id,
                            'user_id': record.user_id,
                            'conversation_id': record.conversation_id,
                            'attempt': record.attempt,
                            'background_active': active_background + claimed_background,
                        },
                    )
            task = asyncio.create_task(
                self._process_guarded(record, stop=shutdown),
                name=f'run:{record.run_id}',
            )
            active.add(task)
            if is_background:
                self._active_background_tasks.add(task)

    async def _drain(self, active: set[asyncio.Task[None]], hard_stop: asyncio.Event) -> None:
        """Дать активным запускам завершиться, затем закрыть поток.

        Незавершённый запуск остаётся `running`: его переведёт в `interrupted`
        reconcile после истечения lease. Статус `cancelled` при остановке не
        ставится, иначе SIGTERM выглядел бы решением пользователя.
        """
        if not active:
            return
        _log.info(
            'worker останавливается: ждём активные запуски',
            extra={'worker_id': self.worker_id, 'count': len(active), 'drain_seconds': self._drain_timeout},
        )
        if self._drain_timeout > 0:
            done, pending = await asyncio.wait(active, timeout=self._drain_timeout)
            for task in done:
                active.discard(task)
                self._active_background_tasks.discard(task)
                self._consume_task(task)
        else:
            pending = set(active)
        if pending:
            _log.warning(
                'drain_timeout истёк: чтение активных запусков закрывается',
                extra={'worker_id': self.worker_id, 'count': len(pending)},
            )
            hard_stop.set()
            await asyncio.gather(*pending, return_exceptions=True)
            active.difference_update(pending)
            self._active_background_tasks.difference_update(pending)

    async def _reconcile_if_due(self) -> None:
        """Периодически возвращать просроченные запуски в очередь или прерывать их."""
        now = time.monotonic()
        if now - self._last_reconcile < self._reconcile_interval:
            return
        self._last_reconcile = now
        try:
            restored = await self._runs.reconcile_stale()
        except Exception as exc:  # noqa: BLE001 - reconcile не должен останавливать worker
            _log.warning('периодический reconcile не удался', extra={'error_type': type(exc).__name__})
        else:
            if restored:
                _log.warning('восстановлены незавершённые запуски', extra={'count': restored})
        await self._sweep_common()

    async def _process_in_scope(self, record: RunRecord, *, stop: asyncio.Event | None) -> None:
        """Исполнить запуск внутри run-scope, не меняя семантику исключений."""
        with self.run_scope(record):
            await self.process(record, stop=stop)

    async def tick(self, *, stop: asyncio.Event | None = None) -> int:  # noqa: C901 - однопроходный claim-цикл тестов
        """Захватить и обработать пачку запусков; вернуть число захваченных.

        Внутри пачки запуски исполняются параллельно, но не больше
        `max_concurrent_runs`. `run_forever` использует постоянный набор задач;
        `tick` оставлен как однопроходный вход для тестов и скриптов.

        Args:
            stop: Событие остановки worker'а; прерывает текущий stream и не даёт
                захватывать новые запуски.
        """
        if stop is not None and stop.is_set():
            return 0
        limit = min(self._claim_batch, self._max_concurrent_runs)
        candidates = await self._candidates_for_slots(limit, max_background=self._background_worker_slots)
        records_by_id = await self._classify_candidates(candidates)
        records: list[RunRecord] = []
        claimed_background = 0
        for index, run_id in enumerate(candidates):
            if stop is not None and stop.is_set():
                break
            candidate = records_by_id.get(run_id)
            if self._is_background(candidate) and claimed_background >= self._background_worker_slots:
                continue
            with self._trace_scope(run_id=run_id, phase='claim'):
                record = await self._claim_record(run_id)
            if record is None:
                continue
            if self._is_background(record):
                claimed_background += 1
                if any(
                    later in records_by_id and not self._is_background(records_by_id[later])
                    for later in candidates[index + 1 :]
                ):
                    _log.info(
                        'фон опередил интерактивный запуск в claim',
                        extra={
                            'code': 'interactive_preempted',
                            'worker_id': self.worker_id,
                            'run_id': record.run_id,
                            'user_id': record.user_id,
                            'conversation_id': record.conversation_id,
                            'attempt': record.attempt,
                        },
                    )
            records.append(record)
        if not records:
            return 0
        tasks = [asyncio.create_task(self._process_in_scope(record, stop=stop)) for record in records]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return len(records)


__all__ = [
    'CANCELLED_MESSAGE',
    'DEFAULT_DELTA_FLUSH_CHARS',
    'DEFAULT_DELTA_FLUSH_MS',
    'INTERNAL_ERROR_MESSAGE',
    'RunWorker',
]
