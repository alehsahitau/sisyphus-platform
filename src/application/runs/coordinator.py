"""Координатор durable run core: приём, claim/lease, запись событий, восстановление.

Политика (а не хранение) живёт здесь:
    * `accept()` — запуск сохраняется **до** старта исполнения;
    * `claim()/heartbeat()` — worker удерживает lease и продлевает его;
    * `reconcile_stale()` — после рестарта процесса «зависшие» `running` получают
      одну попытку checkpoint-resume, затем становятся `interrupted`;
    * `record()` — семантические события попадают в журнал (дельты по умолчанию не пишутся:
      они восстанавливаются из `message.final`, а не нужны в БД на каждый токен).

Модуль зависит только от портов и `src.application.events`.
"""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.events import TRANSIENT_EVENT_KINDS, RunStatus, is_terminal_run_status
from src.application.runs.dto import RunEventRecord, RunLease, RunMetrics, RunRecord
from src.application.runs.policy import normalize_required_credentials
from src.application.runs.ports import RunHeartbeatStatus

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from src.application.conversations.dto import FinalReply
    from src.application.events import EventKind
    from src.application.runs.ports import RunEventStorePort, RunFinalizerPort, RunRepositoryPort
    from src.application.secrets.dto import RunSecretRef

# Прикладной слой не импортирует `src.infrastructure`: namespace `src.*` подключается
# к тому же хендлеру с маскированием в `setup_logging`.
_log = logging.getLogger(__name__)

#: События, которые по умолчанию не попадают в журнал (восстанавливаются из финала).
_TRANSIENT_KINDS = TRANSIENT_EVENT_KINDS


class RunCoordinator:
    """Приём запусков, lease-политика и журнал событий.

    Attributes:
        lease_seconds: Длительность lease по умолчанию.
    """

    def __init__(
        self,
        *,
        runs: RunRepositoryPort,
        events: RunEventStorePort,
        clock: Callable[[], datetime] | None = None,
        lease_seconds: float = 30.0,
        id_factory: Callable[[], str] | None = None,
        persist_deltas: bool = False,
        finalizer: RunFinalizerPort | None = None,
    ) -> None:
        """Собрать координатор.

        Args:
            runs: Хранилище запусков.
            events: Журнал событий.
            clock: Источник времени (тесты подменяют детерминированными часами).
            lease_seconds: Длительность lease для worker'а.
            id_factory: Генератор `run_id` (детерминизм в тестах).
            persist_deltas: Писать ли `message.delta` в журнал (по умолчанию нет).
            finalizer: Атомарный финал (событие + статус + вход); `None` — путь без финализатора.
        """
        self._runs = runs
        self._events = events
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self.lease_seconds = lease_seconds
        self._id_factory = id_factory or (lambda: uuid4().hex)
        self._persist_deltas = persist_deltas
        self._finalizer = finalizer

    async def accept(  # noqa: PLR0913 - контракт приёма собран из именованных полей
        self,
        *,
        conversation_id: str,
        thread_id: str,
        user_id: str,
        agent_id: str,
        idempotency_key: str | None = None,
        run_id: str | None = None,
        prompt: str | None = None,
        secret_refs: Sequence[RunSecretRef] | None = None,
        fingerprint: str | None = None,
        provider: str = '',
        model: str = '',
        reasoning: str = '',
        goal_id: str = '',
        execution_class: str = 'interactive',
        required_credentials: Sequence[str] = (),
        requested_model: str = '',
        requested_reasoning: str = '',
        gearshift_gear: str = '',
    ) -> RunRecord:
        """Сохранить принятый запуск и, если передан `prompt`, его вход.

        Запуск и вход пишутся одной операцией порта: worker не может захватить
        запуск до сохранения хода. Повтор с тем же ключом возвращает исходную
        запись, не перезаписывая вход.

        Args:
            conversation_id: Пользовательский разговор.
            thread_id: Контекст исполнения графа.
            user_id: Владелец запуска.
            agent_id: Разрешённый сервером агент.
            idempotency_key: Ключ повтора команды (повтор вернёт существующий запуск).
            run_id: Явный идентификатор (иначе генерируется).
            prompt: Входной ход; `None` — вход не сохраняется (совместимый путь дозаполнения).
            secret_refs: Непрозрачные ссылки Secret Vault (не входят в fingerprint).
            fingerprint: Хэш содержимого команды для проверки конфликта ключа.
            provider: Выбранный провайдер; пусто — по умолчанию.
            model: Выбранная модель; пусто — модель профиля.
            reasoning: Уровень reasoning из клиентского пикера.
            goal_id: Цель, в рамках которой выпускается запуск.
            execution_class: Класс исполнения (`interactive`/`goal`/`watch`).
            required_credentials: Несекретные имена ключей для resume.
            requested_model: Запрошенная модель (`'auto'` или явная).
            requested_reasoning: Запрошенный reasoning (`'auto'` или явный).
            gearshift_gear: Активная передача CognitiveGearshift (`''`, если нет).

        Returns:
            Сохранённая запись запуска.

        Raises:
            ApplicationError: Хранилище отклонило запись (занятый `run_id`, Q1,
                конфликт `idempotency_key` с другим содержимым).
        """
        record = self.prepare_accept(
            conversation_id=conversation_id,
            thread_id=thread_id,
            user_id=user_id,
            agent_id=agent_id,
            idempotency_key=idempotency_key,
            run_id=run_id,
            provider=provider,
            model=model,
            reasoning=reasoning,
            goal_id=goal_id,
            execution_class=execution_class,
            required_credentials=required_credentials,
            requested_model=requested_model,
            requested_reasoning=requested_reasoning,
            gearshift_gear=gearshift_gear,
        )
        accepted, created = await self._runs.accept_with_input(
            run=record,
            prompt=prompt,
            secret_refs=secret_refs,
            fingerprint=fingerprint,
        )
        if not created:
            _log.info(
                'повторная команда: возвращён существующий запуск',
                extra={'run_id': accepted.run_id, 'conversation_id': conversation_id},
            )
        return accepted

    def prepare_accept(  # noqa: PLR0913 - контракт приёма собран из именованных полей
        self,
        *,
        conversation_id: str,
        thread_id: str,
        user_id: str,
        agent_id: str,
        idempotency_key: str | None = None,
        run_id: str | None = None,
        provider: str = '',
        model: str = '',
        reasoning: str = '',
        goal_id: str = '',
        execution_class: str = 'interactive',
        required_credentials: Sequence[str] = (),
        requested_model: str = '',
        requested_reasoning: str = '',
        gearshift_gear: str = '',
    ) -> RunRecord:
        """Собрать запись запуска без записи в хранилище.

        `run_id` и время берутся из координатора: внешняя транзакция приёма
        должна вставить запуск и вход под одним идентификатором. Имена
        требуемых ключей нормализуются здесь, чтобы порт получал уже
        безопасное значение. Пустые `requested_*` наследуют resolved-выбор,
        сохраняя совместимость старых вызовов.
        """
        now = self._clock()
        return RunRecord(
            run_id=run_id or self._id_factory(),
            conversation_id=conversation_id,
            thread_id=thread_id,
            user_id=user_id,
            agent_id=agent_id,
            status=RunStatus.ACCEPTED,
            provider=provider,
            model=model,
            reasoning=reasoning,
            goal_id=goal_id,
            execution_class=execution_class,
            required_credentials=normalize_required_credentials(required_credentials),
            idempotency_key=idempotency_key,
            created_at=now,
            updated_at=now,
            requested_model=requested_model or model,
            requested_reasoning=requested_reasoning or reasoning,
            gearshift_gear=gearshift_gear,
        )

    def new_run_id(self) -> str:
        """Сгенерировать `run_id` до сборки записи (ранний резолв передач)."""
        return self._id_factory()

    async def record(
        self,
        events: Sequence[RunEventRecord] | RunEventRecord,
        *,
        lease: RunLease | None = None,
    ) -> int:
        """Сохранить семантические события; `last_seq` обновляет порт журнала.

        Args:
            events: Одно событие или пачка событий.
            lease: Владелец попытки; с ним запись разрешена только текущему
                `attempt` и `worker_id`, иначе возвращается `-1`.

        Returns:
            Последний сохранённый `seq` (`-1`, если всё отфильтровано, дубликаты
            или запись отклонена по владению).
        """
        batch = [events] if isinstance(events, RunEventRecord) else list(events)
        filtered = [event for event in batch if self._persist_deltas or event.kind not in _TRANSIENT_KINDS]
        if not filtered:
            return -1
        run_ids = {event.run_id for event in filtered}
        if len(run_ids) > 1:
            # Один last_seq на пачку не описывает несколько запусков: курсор одного
            # получил бы sequence другого. Смешанная пачка отклоняется целиком.
            _log.error('пакет событий относится к разным запускам', extra={'run_ids': sorted(run_ids)})
            return -1
        if lease is not None and any(event.run_id != lease.run_id for event in filtered):
            _log.warning('событие относится к другому запуску', extra={'run_id': lease.run_id})
            return -1
        return await self._events.append(filtered, lease=lease, now=self._clock())

    async def save_input(
        self,
        *,
        run_id: str,
        prompt: str,
        secret_refs: Sequence[RunSecretRef] | None = None,
    ) -> bool:
        """Сохранить входной ход запуска и непрозрачные ссылки Secret Vault.

        Returns:
            `True`, если вход вставлен; `False`, если он уже существует.
        """
        return await self._runs.save_input(
            run_id=run_id,
            prompt=prompt,
            now=self._clock(),
            secret_refs=secret_refs,
        )

    async def input_for(self, run_id: str) -> str | None:
        """Вернуть входной ход запуска либо `None`, если он недоступен."""
        return await self._runs.get_input(run_id)

    async def secret_refs_for(self, run_id: str) -> tuple[RunSecretRef, ...]:
        """Вернуть непрозрачные ссылки Secret Vault запуска (без значений)."""
        return await self._runs.get_input_secret_refs(run_id)

    async def drop_input(self, run_id: str) -> None:
        """Удалить входной ход после терминального статуса (privacy minimization)."""
        try:
            await self._runs.delete_input(run_id)
        except Exception as exc:  # noqa: BLE001 - очистка PII не должна ломать завершение запуска
            _log.warning(
                'не удалось удалить входной ход запуска',
                extra={'run_id': run_id, 'error_type': type(exc).__name__},
            )

    async def claimable(
        self,
        *,
        limit: int = 10,
        max_active_per_user: int | None = None,
        max_running_subagent: int | None = None,
        background_age_boost_after_sec: float = 120.0,
        max_background_candidates: int | None = None,
        prefer_foreground: bool = False,
    ) -> list[str]:
        """Вернуть запуски, которые worker может попытаться захватить (по приоритету)."""
        return await self._runs.list_claimable(
            now=self._clock(),
            limit=limit,
            max_active_per_user=max_active_per_user,
            max_running_subagent=max_running_subagent,
            background_age_boost_after_sec=background_age_boost_after_sec,
            max_background_candidates=max_background_candidates,
            prefer_foreground=prefer_foreground,
        )

    async def requeue(
        self,
        run_id: str,
        *,
        decisions: Sequence[dict[str, str]],
    ) -> RunRecord:
        """Вернуть запуск из `awaiting_decision` в очередь на resume с решениями HITL.

        Ссылки Secret Vault остаются в `app.run_inputs` до терминала: worker
        повторно разрешит их на resume с проверкой владельца и отзыва.

        Raises:
            NotFoundError: Если запуск не найден или уже не ждёт решения.
        """
        updated = await self._runs.requeue(
            run_id=run_id,
            decisions=decisions,
            now=self._clock(),
        )
        if updated is None:
            raise NotFoundError('Запуск не ожидает решения.', details={'run_id': run_id})
        _log.info('запуск поставлен в очередь на возобновление', extra={'run_id': run_id})
        return updated

    async def claim(
        self,
        run_id: str,
        *,
        worker_id: str,
        max_active_per_user: int | None = None,
        max_running_subagent: int | None = None,
    ) -> RunRecord | None:
        """Захватить запуск worker'ом (accepted/истёкший lease → running)."""
        now = self._clock()
        claim_started = time.monotonic()
        claimed = await self._runs.claim(
            run_id=run_id,
            worker_id=worker_id,
            lease_seconds=self.lease_seconds,
            now=now,
            max_active_per_user=max_active_per_user,
            max_running_subagent=max_running_subagent,
        )
        claim_latency_ms = max(0, int((time.monotonic() - claim_started) * 1000))
        if claimed is not None:
            claimed = replace(claimed, claim_latency_ms=claim_latency_ms)
            _log.info(
                'запуск захвачен worker-ом',
                extra={
                    'run_id': run_id,
                    'worker_id': worker_id,
                    'attempt': claimed.attempt,
                    'queue_wait_sec': (
                        round((now - claimed.created_at).total_seconds(), 3) if claimed.created_at is not None else None
                    ),
                },
            )
        return claimed

    async def request_cancel(self, run_id: str) -> RunRecord:
        """Выставить durable-флаг отмены (идемпотентно; терминальный запуск возвращается как есть)."""
        updated = await self._runs.request_cancel(run_id=run_id, now=self._clock())
        if updated is not None:
            _log.info('запрошена отмена запуска', extra={'run_id': run_id})
            return updated
        record = await self._runs.get(run_id)
        if record is None:
            raise NotFoundError('Запуск не найден.', details={'run_id': run_id})
        return record

    async def is_cancel_requested(self, run_id: str) -> bool:
        """Вернуть признак запрошенной отмены (проверяется исполнителем)."""
        return await self._runs.is_cancel_requested(run_id)

    async def request_steer(self, run_id: str) -> bool:
        """Выставить durable-флаг «доставить очередь сейчас» (только `running`)."""
        updated = await self._runs.request_steer(run_id=run_id, now=self._clock())
        if updated is None:
            return False
        _log.info('запрошена немедленная доставка очереди', extra={'run_id': run_id})
        return True

    async def is_steer_requested(self, run_id: str) -> bool:
        """Вернуть признак запрошенной немедленной доставки."""
        return await self._runs.is_steer_requested(run_id)

    async def clear_steer(self, run_id: str, *, lease: RunLease | None = None) -> None:
        """Снять флаг после вливания очереди.

        Args:
            run_id: Идентификатор запуска.
            lease: Право записи текущей попытки; с ним флаг снимает только
                владелец, а протухший процесс не обслуживает чужую просьбу.
        """
        await self._runs.clear_steer(run_id=run_id, now=self._clock(), lease=lease)

    async def heartbeat(self, run_id: str, *, worker_id: str, attempt: int | None = None) -> bool:
        """Продлить lease запуска (с `attempt` — только текущей попытке)."""
        return await self._runs.heartbeat(
            run_id=run_id,
            worker_id=worker_id,
            lease_seconds=self.lease_seconds,
            now=self._clock(),
            attempt=attempt,
        )

    async def heartbeat_status(
        self,
        run_id: str,
        *,
        worker_id: str,
        attempt: int | None = None,
    ) -> RunHeartbeatStatus:
        """Продлить lease и одним запросом получить tombstone, cancel и steer.

        Наследник, переопределивший `heartbeat` (своя политика lease), сохраняет
        решение о владении: флаги тогда читаются отдельными портовыми методами.
        """
        if type(self).heartbeat is not RunCoordinator.heartbeat:
            alive = await self.heartbeat(run_id, worker_id=worker_id, attempt=attempt)
            if not alive:
                return RunHeartbeatStatus(alive=False)
            return RunHeartbeatStatus(
                alive=True,
                cancel_requested=await self.is_cancel_requested(run_id),
                steer_requested=await self.is_steer_requested(run_id),
            )
        return await self._runs.heartbeat_status(
            run_id=run_id,
            worker_id=worker_id,
            lease_seconds=self.lease_seconds,
            now=self._clock(),
            attempt=attempt,
        )

    async def finish(
        self,
        run_id: str,
        *,
        status: RunStatus,
        worker_id: str | None = None,
        error: dict[str, str] | None = None,
        attempt: int | None = None,
        trace_id: str | None = None,
        trace_parent: str | None = None,
    ) -> RunRecord:
        """Перевести запуск в терминальный статус (или `awaiting_decision`).

        Args:
            run_id: Идентификатор запуска.
            status: Новый статус.
            worker_id: Владелец lease (обязателен для worker-пути).
            error: Типизированная ошибка `{'code','message'}` для неуспеха.
            attempt: Номер попытки; с ним переход разрешён только этой попытке.
            trace_id: Trace id запуска; `None` не затирает сохранённый.
            trace_parent: W3C traceparent accept-спана; `None` не затирает сохранённый.

        Returns:
            Обновлённая запись запуска.

        Raises:
            NotFoundError: Если запуск не найден или переход запрещён (чужой lease/attempt,
                терминальный).
        """
        return await self._transition(
            run_id,
            status=status,
            worker_id=worker_id,
            attempt=attempt,
            error=error,
            trace_id=trace_id,
            trace_parent=trace_parent,
        )

    @property
    def supports_atomic_final_reply(self) -> bool:
        """Может ли финализатор записать финальный ответ в той же транзакции."""
        return bool(getattr(self._finalizer, 'supports_atomic_final_reply', False))

    @property
    def cancels_pending_messages(self) -> bool:
        """Закрывает ли финализатор очередь сообщений в терминальной транзакции."""
        return bool(getattr(self._finalizer, 'cancels_pending_messages', False))

    async def finalize(  # noqa: PLR0913 - контракт финала собран из именованных полей
        self,
        run_id: str,
        *,
        status: RunStatus,
        event: RunEventRecord,
        worker_id: str | None = None,
        error: dict[str, str] | None = None,
        metrics: RunMetrics | None = None,
        resume_payload: dict[str, object] | None = None,
        attempt: int | None = None,
        final_reply: FinalReply | None = None,
        trace_id: str | None = None,
        trace_parent: str | None = None,
    ) -> RunRecord:
        """Атомарно зафиксировать терминальное событие, статус и удаление входа.

        Args:
            run_id: Идентификатор запуска.
            status: Итоговый статус (терминальный или `awaiting_decision`).
            event: Уже собранное событие `run.terminal` с тем же `run_id`.
            worker_id: Владелец lease (обязателен для worker-пути).
            error: Типизированная ошибка `{'code','message'}` для неуспеха.
            metrics: Метрики запуска для `app.run_metrics` (usage/cost/причина).
            resume_payload: Дополнительные данные паузы HITL (например, бюджет).
            attempt: Номер попытки; с ним финал разрешён только текущему владельцу.
            final_reply: Финальный ответ для записи в той же транзакции.
            trace_id: 32-hex trace id активного спана запуска; `None` не затирает
                уже сохранённое значение при resume.
            trace_parent: W3C traceparent accept-спана; `None` не затирает
                сохранённое значение при resume.

        Returns:
            Обновлённая запись запуска.

        Raises:
            InvalidCommandError: Событие относится к другому запуску.
            NotFoundError: Запуск не найден, уже завершён или lease уже чужой.
        """
        if event.run_id != run_id:
            raise InvalidCommandError(
                'Терминальное событие относится к другому запуску.',
                details={'run_id': run_id, 'event_run_id': event.run_id},
            )
        now = self._clock()
        if self._finalizer is not None:
            updated = await self._finalizer.finalize(
                run_id=run_id,
                worker_id=worker_id,
                status=status,
                event=event,
                now=now,
                error_code=(error or {}).get('code'),
                error_message=(error or {}).get('message'),
                metrics=metrics,
                resume_payload=resume_payload,
                attempt=attempt,
                final_reply=final_reply,
                trace_id=trace_id,
                trace_parent=trace_parent,
            )
            if updated is None:
                raise NotFoundError(
                    'Запуск не найден, уже завершён или lease уже не принадлежит worker-у.',
                    details={'run_id': run_id},
                )
            return updated
        # Fallback для сборок без финализатора (тестовые адаптеры).
        # Статус меняется до записи события: проигравший гонку не добавит второй
        # terminal, даже если транзакции нет.
        updated = await self.finish(
            run_id,
            status=status,
            worker_id=worker_id,
            attempt=attempt,
            error=error,
            trace_id=trace_id,
            trace_parent=trace_parent,
        )
        try:
            # `finish` уже проверил владельца и снял lease: lease-guard здесь
            # отклонил бы собственную запись.
            await self.record(event)
        finally:
            if is_terminal_run_status(status):
                await self.drop_input(run_id)
        return updated

    async def _transition(
        self,
        run_id: str,
        *,
        status: RunStatus,
        worker_id: str | None = None,
        error: dict[str, str] | None = None,
        attempt: int | None = None,
        trace_id: str | None = None,
        trace_parent: str | None = None,
    ) -> RunRecord:
        """Применить смену статуса через порт и типизировать отказ."""
        updated = await self._runs.transition(
            run_id=run_id,
            status=status,
            now=self._clock(),
            worker_id=worker_id,
            error_code=(error or {}).get('code'),
            error_message=(error or {}).get('message'),
            attempt=attempt,
            trace_id=trace_id,
            trace_parent=trace_parent,
        )
        if updated is None:
            raise NotFoundError('Запуск не найден или уже завершён другим worker-ом.', details={'run_id': run_id})
        return updated

    async def reconcile_stale(self) -> int:
        """Вернуть просроченный `running` в очередь или прервать после лимита."""
        return await self._runs.reconcile_stale(now=self._clock())

    async def get(self, run_id: str) -> RunRecord | None:
        """Вернуть запуск по идентификатору."""
        return await self._runs.get(run_id)

    async def get_many(self, run_ids: Sequence[str]) -> dict[str, RunRecord]:
        """Вернуть запуски по набору id одним запросом."""
        return await self._runs.get_many(run_ids)

    async def events_after(self, run_id: str, *, after_seq: int = -1, limit: int = 500) -> list[RunEventRecord]:
        """Вернуть сохранённые события для replay/восстановления проекции."""
        return await self._events.list_after(run_id=run_id, after_seq=after_seq, limit=limit)

    async def events_by_kind(
        self,
        run_id: str,
        *,
        kind: EventKind,
        after_seq: int = -1,
        limit: int = 500,
    ) -> list[RunEventRecord]:
        """Вернуть события одного вида для metadata ответа и восстановления."""
        return await self._events.events_by_kind(
            run_id=run_id,
            kind=kind,
            after_seq=after_seq,
            limit=limit,
        )

    async def list_awaiting_before(self, *, cutoff: datetime, limit: int) -> tuple[RunRecord, ...]:
        """Вернуть ожидающие решения запуски, не обновлявшиеся после `cutoff`."""
        return await self._runs.list_awaiting_before(cutoff=cutoff, limit=limit)

    async def delete_stale_inputs(self, *, cutoff: datetime, limit: int) -> int:
        """Удалить входы терминальных запусков старше `cutoff`."""
        return await self._runs.delete_stale_inputs(cutoff=cutoff, limit=limit)

    async def last_seq(self, run_id: str) -> int:
        """Вернуть фактический последний `seq` журнала (не доверяя `last_seq` записи)."""
        return await self._events.last_seq(run_id)


__all__ = ['RunCoordinator']
