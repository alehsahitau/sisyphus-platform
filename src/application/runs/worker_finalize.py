"""Финализация durable-запуска: терминальное событие, история, degraded и очистка.

`WorkerFinalizeMixin` фиксирует статус одной транзакцией вместе с финальным
ответом. Если атомарная запись истории недоступна или падает, `completed`
превращается в `degraded(history_write_failed)`: ответ остаётся в журнале
событий, но не выдаётся как восстановимый после reload.

После терминального статуса миксин гасит pending proposals, чтобы side effects
не пережили запуск, а также просит слой трейсинга отправить спаны запуска (хук
не блокирует финал). Секреты в `app.run_inputs` не хранятся: там только ссылки
Secret Vault, а строка входа удаляется терминальной транзакцией.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.citations import citations_from_message_final, message_metadata_with_citations
from src.application.conversations.dto import (
    ConversationRecord,
    FinalReply,
    MessageRecord,
    conversation_kind_for,
)
from src.application.conversations.visibility import (
    SYSTEM_ORIGIN_METADATA_KEY,
    SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP,
)
from src.application.errors import FinalReplyWriteError, RunFinalizeUnavailableError
from src.application.events import (
    RUNTIME_CONTRACT_CODE,
    EventFactory,
    EventKind,
    RunStatus,
    is_terminal_run_status,
    normalize_run_status,
)
from src.application.runs.dto import RunEventRecord, RunMetrics
from src.application.runs.policy import (
    ACCOUNT_DELETED_MESSAGE,
    FINALIZE_RETRY_INITIAL_SEC,
    FINALIZE_RETRY_MAX_SEC,
    FINALIZE_RETRY_WINDOW_SEC,
    INTERNAL_ERROR_MESSAGE,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from typing import Any

    from src.application.approvals.ports import ProposalRepositoryPort
    from src.application.autonomy.hitl import AutonomyHitlService
    from src.application.citations import Citation
    from src.application.conversations.history import ConversationHistoryService
    from src.application.events import RuntimeEvent
    from src.application.identity.ports import DeletionTombstonePort
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import RunMessageQueuePort
    from src.application.runs.terminal_hooks import CompositeRunTerminalHook
    from src.application.speculative_fork.adjudicator_service import ForkAdjudicatorService
    from src.application.speculative_fork.advisor import ForkAdvisorService

_log = logging.getLogger(__name__)


def _normalize_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Оставить JSON-объект метаданных сообщения; невалидное значение — пустой объект."""
    if not isinstance(metadata, Mapping):
        return {}
    return {str(key): value for key, value in metadata.items() if isinstance(key, str)}


def _queue_wait_ms(record: RunRecord) -> int:
    """Вернуть ожидание в очереди от приёма до фактического старта."""
    if record.created_at is None or record.started_at is None:
        return 0
    return max(0, int((record.started_at - record.created_at).total_seconds() * 1000))


async def load_turn_prompt(runs: RunCoordinator, run_id: str) -> str:
    """Прочитать исходный prompt запуска для границы citations на resume.

    Если вход отсутствует, границу дополнительно держит серверный маркер
    сообщения в checkpoint. Сбой чтения не отменяет resume и логируется без
    текста хода.
    """
    try:
        prompt = await runs.input_for(run_id)
    except Exception as exc:  # noqa: BLE001 - вспомогательная граница не должна отменять resume
        _log.warning(
            'не удалось прочитать исходный ход запуска',
            extra={'run_id': run_id, 'error_type': type(exc).__name__},
        )
        return ''
    return prompt if isinstance(prompt, str) else ''


def parse_final_citations(run_id: str, event: RuntimeEvent) -> tuple[Citation, ...]:
    """Разобрать citations текущего `message.final` без порчи финального ответа.

    Сбой разбора не должен терять текст и metadata ответа: citations
    опускаются целиком, а лог не содержит payload/ref/PII.
    """
    try:
        return citations_from_message_final(event.payload)
    except Exception as exc:  # noqa: BLE001 - битые citations не отменяют финальный ответ
        _log.warning(
            'citations финального сообщения не разобраны',
            extra={'run_id': run_id, 'error_type': type(exc).__name__},
        )
        return ()


class WorkerFinalizeMixin:
    """Записывать терминальный статус запуска и его историю.

    Миксин ожидает атрибуты, которые выставляет `RunWorker.__init__`.
    """

    _runs: RunCoordinator
    worker_id: str
    _history: ConversationHistoryService | None
    _proposals: ProposalRepositoryPort | None
    _terminal_hooks: CompositeRunTerminalHook
    _tombstones: DeletionTombstonePort | None
    _flush_tracing: Callable[[], object] | None
    _run_messages: RunMessageQueuePort | None
    _trace_id_provider: Callable[[], str | None]
    _autonomy: AutonomyHitlService | None
    _fork_advisor: ForkAdvisorService | None
    _fork_adjudicator: ForkAdjudicatorService | None

    async def _flush_traces(self, record: RunRecord) -> None:
        """Отправить трейсы завершённого запуска, не задерживая финал.

        Статус и ответ к этому моменту уже зафиксированы, поэтому сбой хука
        остаётся предупреждением: терять из-за трейсинга результат нельзя.
        """
        if self._flush_tracing is None:
            return
        try:
            self._flush_tracing()
        except Exception as exc:  # noqa: BLE001 - трейсинг не должен ломать финал
            _log.warning(
                'трейсы завершённого запуска не отправлены',
                extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
            )

    async def _cancel_pending_messages(self, record: RunRecord) -> None:
        """Закрыть остаток очереди, если терминальная транзакция этого не сделала.

        PostgreSQL-финализатор переводит `queued → cancelled` в той же
        транзакции (`cancels_pending_messages = True`), поэтому worker не делает
        лишний round trip. In-memory очередь живёт отдельно от финализатора:
        без этого вызова сообщение, принятое после последнего вызова модели,
        осталось бы `queued` у завершённого запуска. Сбой очистки не отменяет
        уже зафиксированный финал — он остаётся предупреждением.
        """
        if self._run_messages is None or self._runs.cancels_pending_messages:
            return
        try:
            cancelled = await self._run_messages.cancel_pending(record.run_id, now=datetime.now(tz=UTC))
        except Exception as exc:  # noqa: BLE001 - очистка очереди не должна ломать финал
            _log.warning(
                'не удалось отменить остаток очереди завершённого запуска',
                extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
            )
        else:
            if cancelled:
                _log.info(
                    'остаток очереди запуска отменён',
                    extra={'run_id': record.run_id, 'count': cancelled},
                )

    async def _user_deleted(self, user_id: str) -> bool:
        """Проверить durable tombstone удаления аккаунта.

        Сбой чтения трактуется как «не подтверждено»: worker не должен
        останавливать все запуски из-за временной недоступности БД. Активный
        sweep и транзакция удаления остаются второй линией защиты.
        """
        if self._tombstones is None:
            return False
        try:
            return await self._tombstones.is_user_deleted(user_id=user_id)
        except Exception as exc:  # noqa: BLE001 - проверка tombstone не должна ронять исполнение
            _log.error(
                'не удалось проверить tombstone удаления аккаунта',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return False

    async def _finish_deleted(self, record: RunRecord, factory: EventFactory) -> None:
        """Зафиксировать остановку запуска удалённого аккаунта без продолжения графа."""
        _log.warning(
            'запуск остановлен: аккаунт удалён',
            extra={
                'run_id': record.run_id,
                'user_id': record.user_id,
                'worker_id': self.worker_id,
                'attempt': record.attempt,
            },
        )
        await self._finish(
            record,
            factory,
            {
                'status': RunStatus.CANCELLED.value,
                'error': {'code': 'account_deleted', 'message': ACCOUNT_DELETED_MESSAGE},
            },
        )

    @staticmethod
    def _final_reply(
        record: RunRecord,
        terminal: dict[str, Any],
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> FinalReply | None:
        """Собрать финальный ответ для атомарной записи вместе с terminal run."""
        text = str(terminal.get('final_text') or '').strip()
        if not text:
            return None
        now = datetime.now(tz=UTC)
        kind = conversation_kind_for(record.execution_class)
        return FinalReply(
            conversation=ConversationRecord(
                conversation_id=record.conversation_id,
                user_id=record.user_id,
                thread_id=record.thread_id,
                agent_id=record.agent_id,
                title='',
                conversation_kind=kind,
                created_at=record.created_at,
                updated_at=now,
            ),
            message=MessageRecord(
                conversation_id=record.conversation_id,
                message_id=f'{record.run_id}:assistant',
                run_id=record.run_id,
                role='assistant',
                content=text,
                caveat=str(terminal.get('answer_caveat') or ''),
                created_at=now,
                metadata=_normalize_metadata(metadata),
            ),
        )

    async def _final_reply_metadata(
        self,
        record: RunRecord,
        terminal: Mapping[str, Any],
        *,
        citations: Sequence[Citation] = (),
    ) -> dict[str, Any]:
        """Собрать metadata финального ответа: citations потока.

        Citations приходят из последнего `message.final` текущей попытки/потока;
        журнал запуска не сканируется, поэтому старые попытки и прошлые ходы не
        приклеиваются к новому ответу. Пишутся только для непустого ответа
        `completed`/`degraded`; сбой citations опускает их целиком, а финальный
        ответ сохраняется.
        """
        status = str(terminal.get('status') or '')
        if status not in {RunStatus.COMPLETED.value, RunStatus.DEGRADED.value}:
            return {}
        if not str(terminal.get('final_text') or '').strip():
            return {}
        metadata: dict[str, Any] = {}
        if record.execution_class == SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP:
            # Метка ведёт UI-подпись «Продолжение по результатам фоновых задач»;
            # служебный пользовательский вход остаётся скрыт по тому же ключу.
            metadata[SYSTEM_ORIGIN_METADATA_KEY] = SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP
        try:
            metadata.update(message_metadata_with_citations(citations))
        except Exception as exc:  # noqa: BLE001 - metadata citations не должны ломать финал
            _log.warning(
                'citations ответа не записаны в metadata',
                extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
            )
        return metadata

    def _current_trace_id(self, record: RunRecord) -> str | None:
        """Прочитать trace_id активного спана запуска, не ломая финал при сбое."""
        provider: Callable[[], str | None] | None = getattr(self, '_trace_id_provider', None)
        if provider is None:
            return None
        try:
            value = provider()
            return value if isinstance(value, str) or value is None else None
        except Exception as exc:  # noqa: BLE001 - трейс не должен ломать финал запуска
            _log.warning(
                'trace id запуска не получен',
                extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
            )
            return None

    async def _finalize_with_retry(
        self,
        record: RunRecord,
        *,
        status: RunStatus,
        event: RunEventRecord,
        metrics: RunMetrics | None,
        terminal: dict[str, Any],
        final_reply: FinalReply | None,
        trace_id: str | None,
    ) -> None:
        """Удержать полученный результат и повторять финал при недоступной БД.

        Финальная транзакция идемпотентна: повтор после сбоя не создаёт второй
        terminal. Окно повторов короче lease, поэтому чужая попытка не получит
        финал от протухшего worker'а.
        """
        deadline = time.monotonic() + FINALIZE_RETRY_WINDOW_SEC
        delay = FINALIZE_RETRY_INITIAL_SEC
        while True:
            try:
                await self._finalize_terminal(
                    record,
                    status=status,
                    event=event,
                    metrics=metrics,
                    terminal=terminal,
                    final_reply=final_reply,
                    trace_id=trace_id,
                )
                return
            except RunFinalizeUnavailableError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                try:
                    alive = await self._runs.heartbeat(
                        record.run_id,
                        worker_id=self.worker_id,
                        attempt=record.attempt,
                    )
                except Exception as heartbeat_exc:  # noqa: BLE001 - БД недоступна, ждём окно
                    _log.warning(
                        'финал отложен: heartbeat недоступен',
                        extra={
                            'run_id': record.run_id,
                            'attempt': record.attempt,
                            'error_type': type(heartbeat_exc).__name__,
                        },
                    )
                else:
                    if not alive:
                        raise
                _log.warning(
                    'финал отложен: хранилище недоступно',
                    extra={
                        'run_id': record.run_id,
                        'attempt': record.attempt,
                        'delay_sec': round(delay, 3),
                        'error_type': type(exc).__name__,
                    },
                )
                await asyncio.sleep(min(delay, remaining))
                delay = min(delay * 2, FINALIZE_RETRY_MAX_SEC)

    async def _finalize_terminal(
        self,
        record: RunRecord,
        *,
        status: RunStatus,
        event: RunEventRecord,
        metrics: RunMetrics | None,
        terminal: dict[str, Any],
        final_reply: FinalReply | None,
        trace_id: str | None,
    ) -> None:
        """Вызвать финализатор с общим набором аргументов."""
        error = terminal.get('error')
        await self._runs.finalize(
            record.run_id,
            status=status,
            event=event,
            worker_id=self.worker_id,
            attempt=record.attempt,
            error=error if isinstance(error, dict) else None,
            metrics=metrics,
            resume_payload=(
                {'budget': {'usage': terminal.get('usage'), 'elapsed_sec': terminal.get('elapsed_sec') or 0.0}}
                if status is RunStatus.AWAITING_DECISION
                else None
            ),
            final_reply=final_reply,
            trace_id=trace_id,
            trace_parent=record.trace_parent,
        )

    async def _finalize_history_fallback(
        self,
        record: RunRecord,
        factory: EventFactory,
        terminal: dict[str, Any],
        *,
        attempted_status: RunStatus,
        event_seq: int,
        trace_id: str | None,
        metadata: Mapping[str, Any] | None = None,
    ) -> tuple[RunStatus, dict[str, Any]]:
        """Зафиксировать терминал без атомарной истории и попробовать её отдельно.

        `completed` при сбое истории становится `degraded(history_write_failed)`:
        ответ остаётся в `app.run_events`, но не выдаётся как восстановимый.
        Возвращает effective-статус и effective payload, чтобы финальный лог
        отражал фактически зафиксированный degraded-исход, а не исходный `completed`.
        """
        status = RunStatus.DEGRADED if attempted_status is RunStatus.COMPLETED else attempted_status
        payload = dict(terminal)
        payload['status'] = status.value
        if status is RunStatus.DEGRADED:
            payload.setdefault('degraded_reason', 'history_write_failed')
        metrics = RunMetrics.from_terminal_payload(
            run_id=record.run_id,
            agent_id=record.agent_id,
            status=status,
            payload=payload,
            queue_wait_ms=_queue_wait_ms(record),
            claim_latency_ms=record.claim_latency_ms,
        )
        fallback_event = RunEventRecord.from_envelope(factory.emit(EventKind.RUN_TERMINAL, payload))
        await self._finalize_with_retry(
            record,
            status=status,
            event=replace(fallback_event, seq=event_seq),
            metrics=metrics,
            terminal=payload,
            final_reply=None,
            trace_id=trace_id,
        )
        _log.warning(
            'запуск зафиксирован без атомарной истории',
            extra={'run_id': record.run_id, 'status': status.value},
        )
        if self._history is None:
            return status, payload
        try:
            saved = await self._history.record_final_reply(
                conversation_id=record.conversation_id,
                user_id=record.user_id,
                thread_id=record.thread_id,
                agent_id=record.agent_id,
                run_id=record.run_id,
                payload=payload,
                conversation_kind=conversation_kind_for(record.execution_class),
                metadata=metadata,
            )
        except Exception as exc:  # noqa: BLE001 - терминал уже зафиксирован
            _log.warning(
                'повторная запись истории не удалась',
                extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
            )
        else:
            if saved:
                _log.info('ответ записан в историю после деградации', extra={'run_id': record.run_id})
        return status, payload

    async def _finish(  # noqa: C901, PLR0912, PLR0915 - линейный протокол финализации
        self,
        record: RunRecord,
        factory: EventFactory,
        terminal: dict[str, Any],
        *,
        citations: Sequence[Citation] = (),
    ) -> None:
        """Записать терминальное событие и применить статус запуска.

        `citations` — уже разобранные citations последнего `message.final`
        текущего потока попытки; другие попытки не подмешиваются.
        """
        trace_id = self._current_trace_id(record)
        status = normalize_run_status(
            terminal.get('status'),
            run_id=record.run_id,
            conversation_id=record.conversation_id,
        )
        if status is RunStatus.FAILED and not isinstance(terminal.get('error'), dict):
            # Причина — нарушение контракта `run.terminal`: generic `internal`
            # уводил бы оператора к ложному источнику сбоя.
            terminal['error'] = {'code': RUNTIME_CONTRACT_CODE, 'message': INTERNAL_ERROR_MESSAGE}
        terminal['status'] = status.value
        terminal_status = is_terminal_run_status(status)
        reply_metadata = (
            await self._final_reply_metadata(record, terminal, citations=citations) if terminal_status else {}
        )
        atomic_reply = self._runs.supports_atomic_final_reply
        if terminal_status and self._history is not None and not atomic_reply:
            history_ok = await self._history.record_final_reply(
                conversation_id=record.conversation_id,
                user_id=record.user_id,
                thread_id=record.thread_id,
                agent_id=record.agent_id,
                run_id=record.run_id,
                payload=terminal,
                conversation_kind=conversation_kind_for(record.execution_class),
                metadata=reply_metadata,
            )
            if not history_ok and status is RunStatus.COMPLETED:
                # Не выдаём completed, если ответ не восстановить после reload.
                status = RunStatus.DEGRADED
                terminal['status'] = status.value
                terminal.setdefault('degraded_reason', 'history_write_failed')
        final_reply = (
            self._final_reply(record, terminal, metadata=reply_metadata)
            if atomic_reply and is_terminal_run_status(status)
            else None
        )
        envelope = factory.emit(EventKind.RUN_TERMINAL, terminal)
        terminal_status = is_terminal_run_status(status)
        metrics = (
            RunMetrics.from_terminal_payload(
                run_id=record.run_id,
                agent_id=record.agent_id,
                status=status,
                payload=terminal,
                queue_wait_ms=_queue_wait_ms(record),
                claim_latency_ms=record.claim_latency_ms,
            )
            if terminal_status
            else None
        )
        finalized_status = status
        effective_terminal = terminal
        finalized = False
        try:
            # Одна транзакция: событие, статус, удаление входа (C5). При отказе
            # ничего не применяется, а не «событие есть, статус отстал».
            event = RunEventRecord.from_envelope(envelope)
            try:
                await self._finalize_with_retry(
                    record,
                    status=status,
                    event=event,
                    metrics=metrics,
                    terminal=terminal,
                    final_reply=final_reply,
                    trace_id=trace_id,
                )
                finalized = True
            except FinalReplyWriteError as exc:
                # Повторяем финал: сбой истории мог быть транзиентным. Если и он
                # не прошёл, фиксируем degraded без истории, а не оставляем run
                # в running до reconcile с потерей уже полученного ответа.
                _log.warning(
                    'финальный ответ не записан в историю, повтор финала',
                    extra={'run_id': record.run_id, 'status': status.value, 'error_type': type(exc).__name__},
                )
                try:
                    await self._finalize_with_retry(
                        record,
                        status=status,
                        event=event,
                        metrics=metrics,
                        terminal=terminal,
                        final_reply=final_reply,
                        trace_id=trace_id,
                    )
                    finalized = True
                except FinalReplyWriteError as exc:
                    _log.error(
                        'финальный ответ не записан в историю, переход в degraded',
                        extra={'run_id': record.run_id, 'status': status.value, 'error_type': type(exc).__name__},
                        exc_info=True,
                    )
                    finalized_status, effective_terminal = await self._finalize_history_fallback(
                        record,
                        factory,
                        terminal,
                        attempted_status=status,
                        event_seq=event.seq,
                        trace_id=trace_id,
                        metadata=reply_metadata,
                    )
                    finalized = True
        except Exception as exc:  # noqa: BLE001 - второй run.terminal писать нельзя
            _log.error(
                'терминальное событие и статус не зафиксированы',
                extra={
                    'run_id': record.run_id,
                    'conversation_id': record.conversation_id,
                    'status': status.value,
                    'attempt': record.attempt,
                    'worker_id': self.worker_id,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            if final_reply is not None:
                # Повтор и degraded-фолбэк не прошли: ответ остался только в памяти,
                # reconcile позже закроет запуск как interrupted.
                _log.error(
                    'финальный ответ не сохранён',
                    extra={
                        'run_id': record.run_id,
                        'status': status.value,
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )
            if terminal_status:
                # Финал откатился целиком; PII всё равно пытаемся убрать отдельно.
                await self._runs.drop_input(record.run_id)
        if terminal_status and finalized:
            # Только после зафиксированного терминала: если финал не прошёл,
            # сообщения ещё может доставить reconcile-resume новой попытки.
            await self._cancel_pending_messages(record)
        if terminal_status and self._proposals is not None:
            # Подтверждение после сбоя/отмены не должно выполнять side effect без продолжения графа.
            try:
                await self._proposals.expire_pending_by_run(
                    run_id=record.run_id,
                    now=datetime.now(tz=UTC),
                )
            except Exception as exc:  # noqa: BLE001 - очистка не должна ломать завершение
                _log.warning(
                    'не удалось погасить proposals завершённого запуска',
                    extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
                )
        if finalized and finalized_status is RunStatus.AWAITING_DECISION:
            # Пауза зафиксирована атомарно; авто-резолв идёт после неё и не меняет статус.
            await self._resolve_autonomy_after_pause(record)
        if terminal_status:
            if not self._terminal_hooks.empty:
                try:
                    terminal_state = replace(record, status=finalized_status)
                    started = record.started_at or record.created_at
                    wall_sec = max(int((datetime.now(tz=UTC) - started).total_seconds()), 0) if started else 0
                    await self._terminal_hooks.on_run_terminal(
                        terminal_state,
                        tokens=metrics.total_tokens if metrics is not None else 0,
                        cost_usd=metrics.cost_usd if metrics is not None else None,
                        wall_sec=wall_sec,
                    )
                except Exception as hook_exc:  # noqa: BLE001 - хуки не отменяют финал
                    _log.warning(
                        'терминальные хуки запуска не выполнены',
                        extra={'run_id': record.run_id, 'error_type': type(hook_exc).__name__},
                    )
            await self._flush_traces(record)
            effective_error = effective_terminal.get('error')
            _log.info(
                'запуск завершён',
                extra={
                    'run_id': record.run_id,
                    'conversation_id': record.conversation_id,
                    'status': str(effective_terminal.get('status') or finalized_status.value),
                    'attempt': record.attempt,
                    'worker_id': self.worker_id,
                    'degraded_reason': effective_terminal.get('degraded_reason'),
                    'error_code': effective_error.get('code') if isinstance(effective_error, dict) else None,
                },
            )
            if finalized:
                await self._run_fork_hooks(
                    record,
                    status=finalized_status,
                    terminal=effective_terminal,
                )

    async def _run_fork_hooks(
        self,
        record: RunRecord,
        *,
        status: RunStatus,
        terminal: Mapping[str, Any],
    ) -> None:
        """Вызвать ForkAdvisor/ForkAdjudicator после зафиксированного терминала.

        Сбой хука пишется `WARNING` и не меняет статус, историю и уже
        зафиксированный результат запуска.
        """
        advisor = getattr(self, '_fork_advisor', None)
        if advisor is not None and status is RunStatus.COMPLETED and record.execution_class == 'interactive':
            final_text = str(terminal.get('final_text') or '').strip()
            if final_text:
                try:
                    await advisor.consider_completed_run(
                        replace(record, status=status),
                        final_text=final_text,
                    )
                except Exception as exc:  # noqa: BLE001 - советник не меняет финал запуска
                    _log.warning(
                        'fork advisor: хук после финала не выполнен',
                        extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
                    )
        adjudicator = getattr(self, '_fork_adjudicator', None)
        if adjudicator is not None and record.execution_class == 'speculative_fork':
            try:
                await adjudicator.on_branch_terminal(replace(record, status=status))
            except Exception as exc:  # noqa: BLE001 - арбитр не меняет финал ветки
                _log.warning(
                    'fork adjudicator: хук после финала не выполнен',
                    extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
                )

    async def _resolve_autonomy_after_pause(self, record: RunRecord) -> None:
        """Передать зафиксированную паузу `awaiting_decision` сервису автономии.

        Сбой авто-резолва не меняет зафиксированный статус и не роняет worker:
        карточка остаётся пользователю, а причина пишется `WARNING`.
        """
        if self._autonomy is None:
            return
        try:
            await self._autonomy.resolve_after_pause(replace(record, status=RunStatus.AWAITING_DECISION))
        except Exception as exc:  # noqa: BLE001 - автономия не должна ломать финал паузы
            _log.warning(
                'автономия: авто-резолв после паузы не выполнен',
                extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
            )

    async def _finish_failed(self, record: RunRecord, factory: EventFactory, code: str, message: str) -> None:
        """Завершить запуск типизированной ошибкой (вход тоже удаляется)."""
        await self._finish(
            record,
            factory,
            {'status': RunStatus.FAILED.value, 'error': {'code': code, 'message': message}},
        )


__all__ = ['WorkerFinalizeMixin']
