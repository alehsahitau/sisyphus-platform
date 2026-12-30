"""Приём аутентифицированных входящих webhook-событий для триггеров владельца.

Webhook не вводит новых секретов и не принимает произвольный промпт или
параметры агента/модели: он инициирует заранее сохранённый и явно разрешённый
владельцем триггер вида `agent_prompt` с идемпотентным `event_id`.
Резервирование выполняется атомарно под `FOR UPDATE` строки триггера с
арендой диспетчеризации и CAS-записью исхода, чтобы не терять события при
сбое/отсрочке (`deferred`), не обходить суточную квоту при конкурентности и не
перезаписывать `next_fire_at`/`last_fired_at` планировщика.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import (
    InvalidCommandError,
    NotFoundError,
    OperationInProgressError,
    TooManyAttemptsError,
)
from src.application.triggers.dto import TriggerWebhookCommand, TriggerWebhookResult
from src.domain.notification import NotificationKind
from src.domain.schedule import ScheduleError, validate_timezone
from src.domain.trigger import (
    FAILURE_DISABLE_THRESHOLD,
    TriggerKind,
    TriggerPayload,
    TriggerRun,
    TriggerRunStatus,
    WebhookReservationKind,
    utc_now,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.notifications.service import NotificationService
    from src.application.triggers.dispatcher import TriggerDispatcher
    from src.application.triggers.dto import DispatchOutcome
    from src.application.triggers.ports import UserTriggerRepositoryPort
    from src.domain.trigger import UserTrigger

__all__ = [
    'DEFAULT_WEBHOOK_DISPATCH_LEASE_SECONDS',
    'MAX_WEBHOOK_EVENT_ID_CHARS',
    'RETRYABLE_WEBHOOK_FAILURE_CODES',
    'WEBHOOK_EVENT_ID_PATTERN',
    'FireTriggerWebhookUseCase',
    'webhook_conversation_id',
    'webhook_trigger_run_id',
    'webhook_turn_idempotency_key',
]

_log = logging.getLogger(__name__)

#: Максимальная длина идемпотентного идентификатора входящего события.
MAX_WEBHOOK_EVENT_ID_CHARS = 128

#: Допустимый алфавит `event_id` (совпадает с `Idempotency-Key` HTTP API v1).
WEBHOOK_EVENT_ID_PATTERN = re.compile(r'^[A-Za-z0-9._:-]+$')

#: Время аренды незавершённой диспетчеризации до права повтора тем же `event_id`.
DEFAULT_WEBHOOK_DISPATCH_LEASE_SECONDS = 30.0

#: Временные коды отказа `AcceptTurnUseCase`/диспетчера, допускающие повтор с тем же `event_id`.
RETRYABLE_WEBHOOK_FAILURE_CODES: frozenset[str] = frozenset(
    {
        'dispatch_failed',
        'turn_accept_write_failed',
        'run_execution_unavailable',
    }
)

#: Статусы, которые без `run_id` всё равно означают завершённый дубликат.
_TERMINAL_DUPLICATE_STATUSES = frozenset(
    {
        TriggerRunStatus.COMPLETED,
        TriggerRunStatus.AWAITING_DECISION,
    }
)


def _event_digest(trigger_id: str, event_id: str) -> str:
    """Стабильный SHA-256 пары `(trigger_id, event_id)` для durable-дедупликации."""
    return hashlib.sha256(f'{trigger_id}:{event_id}'.encode()).hexdigest()


def webhook_trigger_run_id(trigger_id: str, event_id: str) -> str:
    """Сформировать детерминированный `trigger_run_id` для входящего события."""
    return f'trun_wh_{_event_digest(trigger_id, event_id)[:32]}'


def webhook_turn_idempotency_key(trigger_id: str, event_id: str) -> str:
    """Сформировать детерминированный `idempotency_key` для `AcceptTurnUseCase`."""
    return f'trigger:{trigger_id}:webhook:{_event_digest(trigger_id, event_id)[:32]}'


def webhook_conversation_id(trigger_id: str, event_id: str) -> str:
    """Сформировать детерминированный `conversation_id` для режима `conversation_mode='new'`."""
    return f'trigger-wh-{_event_digest(trigger_id, event_id)[:32]}'


def _require_non_empty(value: str, message: str) -> str:
    """Проверить непустую строку идентификатора."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidCommandError(message)
    return value.strip()


def _validate_event_id(raw: str) -> str:
    """Проверить форму идемпотентного идентификатора входящего события."""
    if not isinstance(raw, str):
        raise InvalidCommandError('Некорректный идентификатор события.', details={'reason': 'invalid_event_id'})
    normalized = raw.strip()
    if (
        not normalized
        or len(normalized) > MAX_WEBHOOK_EVENT_ID_CHARS
        or WEBHOOK_EVENT_ID_PATTERN.fullmatch(normalized) is None
    ):
        raise InvalidCommandError('Некорректный идентификатор события.', details={'reason': 'invalid_event_id'})
    return normalized


def _webhook_scheduled_for(now: datetime, digest: str) -> datetime:
    """Развести разные события в пределах секунды без пересечения границы дня."""
    # Ограничение < 999_000 гарантирует, что +16 мкс при коллизии останутся в той же секунде и сутках.
    microsecond = int(digest[32:37], 16) % 999_000
    return now.replace(microsecond=microsecond)


def _local_date(now: datetime, timezone: str) -> str:
    """Вернуть ISO-дату в часовом поясе триггера с UTC-fallback."""
    try:
        return now.astimezone(validate_timezone(timezone)).date().isoformat()
    except ScheduleError:
        return now.astimezone(UTC).date().isoformat()


class FireTriggerWebhookUseCase:
    """Запустить разрешённый `agent_prompt`-триггер владельца по входящему событию."""

    def __init__(
        self,
        *,
        repository: UserTriggerRepositoryPort,
        dispatcher: TriggerDispatcher,
        notifications: NotificationService | None = None,
        clock: Callable[[], datetime] | None = None,
        dispatch_lease_seconds: float = DEFAULT_WEBHOOK_DISPATCH_LEASE_SECONDS,
    ) -> None:
        """Собрать сценарий поверх существующего репозитория, диспетчера и уведомлений."""
        self._repository = repository
        self._dispatcher = dispatcher
        self._notifications = notifications
        self._clock = clock or utc_now
        self._dispatch_lease_seconds = max(0.0, float(dispatch_lease_seconds))

    async def execute(self, command: TriggerWebhookCommand) -> TriggerWebhookResult:
        """Атомарно проверить права/допуск/дедупликацию/квоту и диспетчеризовать триггер."""
        actor = _require_non_empty(command.user_id, 'Не указан пользователь триггера.')
        trigger_id = _require_non_empty(command.trigger_id, 'Не указан триггер.')
        event_id = _validate_event_id(command.event_id)

        now = self._clock()
        digest = _event_digest(trigger_id, event_id)
        trigger_run_id = webhook_trigger_run_id(trigger_id, event_id)
        turn_key = webhook_turn_idempotency_key(trigger_id, event_id)
        new_conversation_id = webhook_conversation_id(trigger_id, event_id)

        reservation = await self._repository.reserve_webhook_run(
            user_id=actor,
            trigger_id=trigger_id,
            trigger_run_id=trigger_run_id,
            scheduled_for=_webhook_scheduled_for(now, digest),
            retryable_failure_codes=RETRYABLE_WEBHOOK_FAILURE_CODES,
            lease_timeout_seconds=self._dispatch_lease_seconds,
            now=now,
        )

        if reservation.kind is WebhookReservationKind.NOT_FOUND or reservation.trigger is None:
            raise NotFoundError('Триггер не найден.', details={'trigger_id': trigger_id})

        trigger = reservation.trigger
        if reservation.kind is WebhookReservationKind.INELIGIBLE:
            self._ensure_eligible(trigger)
            raise InvalidCommandError(
                'Триггер недоступен для приёма webhook-событий.',
                details={'reason': 'webhook_not_eligible'},
            )

        if reservation.kind is WebhookReservationKind.DUPLICATE and reservation.run is not None:
            return self._duplicate_result(trigger=trigger, existing=reservation.run, event_id=event_id)

        if reservation.kind is WebhookReservationKind.IN_PROGRESS and reservation.run is not None:
            raise OperationInProgressError(
                'Входящее webhook-событие уже обрабатывается: повторите запрос позже.',
                details={
                    'reason': 'webhook_in_progress',
                    'trigger_id': trigger.trigger_id,
                    'trigger_run_id': reservation.run.trigger_run_id,
                },
            )

        if reservation.kind is WebhookReservationKind.BUDGET_EXHAUSTED:
            await self._notify_budget_exhausted(
                trigger,
                local_date=reservation.local_date or _local_date(now, trigger.timezone),
                skip_run_id=reservation.run.trigger_run_id if reservation.run is not None else None,
            )
            raise TooManyAttemptsError(
                'Исчерпан суточный лимит запусков триггера.',
                details={'reason': 'daily_budget_exhausted', 'max_runs_per_day': trigger.max_runs_per_day},
            )

        stored = reservation.run
        if stored is None:  # pragma: no cover - DISPATCH всегда возвращает строку срабатывания
            raise OperationInProgressError(
                'Не удалось зарезервировать срабатывание триггера.',
                details={'reason': 'webhook_reservation_missing', 'trigger_id': trigger.trigger_id},
            )

        outcome = await self._dispatcher.dispatch(
            trigger,
            scheduled_for=stored.scheduled_for,
            idempotency_key=turn_key,
            new_conversation_id=new_conversation_id,
        )
        applied = await self._apply_outcome(trigger=trigger, stored=stored, outcome=outcome, now=self._clock())
        if not applied:
            return await self._resolve_lost_lease(
                trigger=trigger, trigger_run_id=stored.trigger_run_id, event_id=event_id
            )

        return TriggerWebhookResult(
            trigger_id=trigger.trigger_id,
            trigger_run_id=stored.trigger_run_id,
            event_id=event_id,
            status=outcome.status.value,
            run_id=outcome.run_id,
            duplicate=False,
            error_code=outcome.error_code,
            scheduled_for=stored.scheduled_for,
        )

    def _ensure_eligible(self, trigger: UserTrigger) -> None:
        """Проверить вид, явный opt-in владельца и отсутствие паузы."""
        if trigger.kind is not TriggerKind.AGENT_PROMPT:
            raise InvalidCommandError(
                'Входящий webhook доступен только для триггеров вида agent_prompt.',
                details={'reason': 'unsupported_trigger_kind'},
            )
        try:
            payload = TriggerPayload.parse(trigger.kind, trigger.payload, schedule_type=trigger.schedule_type)
        except ValueError as exc:
            raise InvalidCommandError('Некорректный payload триггера.', details={'reason': 'invalid_payload'}) from exc
        if not payload.webhook_enabled:
            raise InvalidCommandError(
                'Для этого триггера не включён приём входящих webhook-событий.',
                details={'reason': 'webhook_not_enabled'},
            )
        if not trigger.enabled:
            raise InvalidCommandError(
                'Триггер на паузе: входящие события не принимаются.',
                details={'reason': 'trigger_paused'},
            )

    def _duplicate_result(
        self,
        *,
        trigger: UserTrigger,
        existing: TriggerRun,
        event_id: str,
    ) -> TriggerWebhookResult:
        """Вернуть сохранённый исход без повторного запуска и расхода квоты."""
        _log.info(
            'повторное webhook-событие триггера подавлено',
            extra={
                'user_id': trigger.user_id,
                'trigger_id': trigger.trigger_id,
                'trigger_run_id': existing.trigger_run_id,
                'status': existing.status.value,
            },
        )
        return TriggerWebhookResult(
            trigger_id=trigger.trigger_id,
            trigger_run_id=existing.trigger_run_id,
            event_id=event_id,
            status=existing.status.value,
            run_id=existing.run_id,
            duplicate=True,
            error_code=existing.error_code,
            scheduled_for=existing.scheduled_for,
        )

    async def _resolve_lost_lease(
        self,
        *,
        trigger: UserTrigger,
        trigger_run_id: str,
        event_id: str,
    ) -> TriggerWebhookResult:
        """Обработать потерю CAS-аренды, не перетирая результат победившего повтора."""
        current = await self._repository.get_run(trigger_id=trigger.trigger_id, trigger_run_id=trigger_run_id)
        if current is not None and (current.run_id is not None or current.status in _TERMINAL_DUPLICATE_STATUSES):
            return self._duplicate_result(trigger=trigger, existing=current, event_id=event_id)
        raise OperationInProgressError(
            'Аренда обработки webhook-события перехвачена: повторите запрос позже.',
            details={
                'reason': 'webhook_in_progress',
                'trigger_id': trigger.trigger_id,
                'trigger_run_id': trigger_run_id,
            },
        )

    async def _apply_outcome(
        self,
        *,
        trigger: UserTrigger,
        stored: TriggerRun,
        outcome: DispatchOutcome,
        now: datetime,
    ) -> bool:
        """Зафиксировать исход по CAS без изменения `next_fire_at` и `last_fired_at`."""
        expected_updated_at = stored.updated_at or now
        is_failure = outcome.status is TriggerRunStatus.FAILED
        is_permanent_failure = is_failure and outcome.error_code not in RETRYABLE_WEBHOOK_FAILURE_CODES
        state = await self._repository.record_webhook_dispatch_result(
            trigger_run_id=stored.trigger_run_id,
            trigger_id=trigger.trigger_id,
            expected_updated_at=expected_updated_at,
            status=outcome.status,
            error_code=outcome.error_code,
            run_id=outcome.run_id,
            last_status=outcome.status.value,
            failure_delta=1 if is_permanent_failure else 0,
            reset_failures=outcome.status is TriggerRunStatus.COMPLETED,
            failure_threshold=FAILURE_DISABLE_THRESHOLD,
            now=now,
        )
        if state is None:
            _log.info(
                'исход webhook-срабатывания пропущен: аренда уже перехвачена',
                extra={
                    'user_id': trigger.user_id,
                    'trigger_id': trigger.trigger_id,
                    'trigger_run_id': stored.trigger_run_id,
                },
            )
            return False
        extra = {
            'user_id': trigger.user_id,
            'trigger_id': trigger.trigger_id,
            'trigger_run_id': stored.trigger_run_id,
            'kind': trigger.kind.value,
            'status': outcome.status.value,
            'error_code': outcome.error_code,
        }
        if is_failure:
            _log.warning('webhook-срабатывание триггера завершилось ошибкой', extra=extra)
        else:
            _log.info('webhook-срабатывание триггера обработано', extra=extra)
        if is_failure and trigger.enabled and not state.enabled:
            await self._publish(
                user_id=trigger.user_id,
                kind=NotificationKind.TRIGGER_PAUSED_FAILURES,
                artifact_id=trigger.trigger_id,
                notification_id=f'trigger-paused-{trigger.trigger_id}-{stored.trigger_run_id}',
                trigger_id=trigger.trigger_id,
            )
        return True

    async def _notify_budget_exhausted(
        self,
        trigger: UserTrigger,
        *,
        local_date: str,
        skip_run_id: str | None,
    ) -> None:
        """Залогировать пропуск по суточной квоте и идемпотентно уведомить владельца."""
        _log.info(
            'webhook-срабатывание триггера пропущено по суточной квоте',
            extra={
                'user_id': trigger.user_id,
                'trigger_id': trigger.trigger_id,
                'trigger_run_id': skip_run_id,
                'status': TriggerRunStatus.SKIPPED_BUDGET.value,
            },
        )
        await self._publish(
            user_id=trigger.user_id,
            kind=NotificationKind.TRIGGER_BUDGET_EXHAUSTED,
            artifact_id=trigger.trigger_id,
            notification_id=f'trigger-budget-{trigger.trigger_id}-{local_date}',
            trigger_id=trigger.trigger_id,
        )

    async def _publish(
        self,
        *,
        user_id: str,
        kind: NotificationKind,
        artifact_id: str,
        notification_id: str,
        trigger_id: str,
    ) -> None:
        """Создать уведомление триггера; сбой уведомления не отменяет исход."""
        if self._notifications is None:
            return
        try:
            await self._notifications.publish(
                user_id=user_id,
                kind=kind,
                artifact_id=artifact_id,
                notification_id=notification_id,
            )
        except Exception as exc:  # noqa: BLE001 - уведомление не должно ломать приём webhook
            _log.warning(
                'уведомление webhook-триггера не создано',
                extra={
                    'user_id': user_id,
                    'trigger_id': trigger_id,
                    'kind': kind.value,
                    'error_type': type(exc).__name__,
                },
            )
