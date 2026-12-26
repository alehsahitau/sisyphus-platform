"""Сценарии CRUD пользовательских триггеров (owner-scoped)."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.triggers.dto import (
    CreateTriggerCommand,
    ListTriggersCommand,
    ToggleTriggerCommand,
    TriggerView,
    UpdateTriggerCommand,
)
from src.domain.schedule import (
    ScheduleError,
    next_cron_fire,
    next_interval_fire,
    validate_cron,
    validate_interval_seconds,
)
from src.domain.trigger import (
    MAX_RUNS_PER_DAY_LIMIT,
    MAX_TRIGGER_NAME_CHARS,
    MAX_TRIGGERS_PER_USER,
    TriggerEventType,
    TriggerKind,
    TriggerPayload,
    TriggerScheduleType,
    UserTrigger,
    new_trigger_id,
    normalize_timezone,
    utc_now,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime

    from src.application.triggers.ports import UserTriggerRepositoryPort

__all__ = [
    'CreateTriggerUseCase',
    'DeleteTriggerUseCase',
    'GetTriggerQuery',
    'ListTriggersQuery',
    'ToggleTriggerUseCase',
    'UpdateTriggerUseCase',
    'UserTriggerService',
    'build_trigger_config',
]

_log = logging.getLogger(__name__)

_MAX_LIST_LIMIT = 100


def _require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца из principal."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь триггера.')
    return user_id.strip()


def _require_trigger_id(trigger_id: str) -> str:
    """Проверить непустой идентификатор триггера."""
    if not isinstance(trigger_id, str) or not trigger_id.strip():
        raise InvalidCommandError('Не указан триггер.')
    return trigger_id.strip()


def _parse_kind(raw: TriggerKind | str) -> TriggerKind:
    """Проверить вид триггера."""
    try:
        return raw if isinstance(raw, TriggerKind) else TriggerKind(str(raw))
    except ValueError as exc:
        raise InvalidCommandError('Неизвестный вид триггера.') from exc


def _parse_schedule_type(raw: TriggerScheduleType | str) -> TriggerScheduleType:
    """Проверить тип расписания."""
    try:
        return raw if isinstance(raw, TriggerScheduleType) else TriggerScheduleType(str(raw))
    except ValueError as exc:
        raise InvalidCommandError('Неизвестный тип расписания триггера.') from exc


def _parse_timezone(raw: str) -> str:
    """Проверить часовой пояс и вернуть каноническое имя."""
    try:
        return normalize_timezone(str(raw or 'UTC'))
    except (ScheduleError, ValueError) as exc:
        raise InvalidCommandError(
            'Некорректный часовой пояс триггера.', details={'reason': 'invalid_timezone'}
        ) from exc


def _validate_limit(value: Any) -> int:
    """Проверить суточный лимит запусков."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_RUNS_PER_DAY_LIMIT:
        raise InvalidCommandError(
            f'Лимит запусков в день должен быть в диапазоне 1..{MAX_RUNS_PER_DAY_LIMIT}.',
            details={'reason': 'invalid_max_runs_per_day'},
        )
    return value


def _validate_name(raw: str) -> str:
    """Проверить название триггера."""
    if not isinstance(raw, str) or not raw.strip():
        raise InvalidCommandError('Название триггера не может быть пустым.')
    name = raw.strip()
    if len(name) > MAX_TRIGGER_NAME_CHARS:
        raise InvalidCommandError(f'Название триггера длиннее {MAX_TRIGGER_NAME_CHARS} символов.')
    return name


def _cron_schedule(
    cron_expr: str | None, *, interval_seconds: int | None, event_type: str | None, timezone: str, now: datetime
) -> dict[str, Any]:
    """Проверить cron-расписание и вернуть поля расписания."""
    if interval_seconds is not None or event_type is not None:
        raise InvalidCommandError('Cron-триггер не принимает interval_seconds или event_type.')
    if not isinstance(cron_expr, str) or not cron_expr.strip():
        raise InvalidCommandError('Для cron-триггера требуется cron_expr.')
    expression = cron_expr.strip()
    try:
        validate_cron(expression, timezone)
        next_fire_at = next_cron_fire(expression, now, timezone)
    except ScheduleError as exc:
        raise InvalidCommandError(str(exc), details={'reason': 'invalid_cron'}) from exc
    return {
        'cron_expr': expression,
        'interval_seconds': None,
        'event_type': None,
        'next_fire_at': next_fire_at,
    }


def _interval_schedule(
    interval_seconds: int | None, *, cron_expr: str | None, event_type: str | None, now: datetime
) -> dict[str, Any]:
    """Проверить интервальное расписание (минимум 15 минут)."""
    if cron_expr is not None or event_type is not None:
        raise InvalidCommandError('Interval-триггер не принимает cron_expr или event_type.')
    if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, int):
        raise InvalidCommandError(
            'Для interval-триггера нужен interval_seconds.', details={'reason': 'invalid_interval'}
        )
    try:
        seconds = validate_interval_seconds(interval_seconds)
    except ScheduleError as exc:
        raise InvalidCommandError(str(exc), details={'reason': 'invalid_interval'}) from exc
    return {
        'cron_expr': None,
        'interval_seconds': seconds,
        'event_type': None,
        'next_fire_at': next_interval_fire(now, seconds),
    }


def _event_schedule(event_type: str | None, *, cron_expr: str | None, interval_seconds: int | None) -> dict[str, Any]:
    """Проверить событийное расписание и тип события."""
    if cron_expr is not None or interval_seconds is not None:
        raise InvalidCommandError('Событийный триггер не принимает cron_expr или interval_seconds.')
    if not isinstance(event_type, str) or event_type not in {item.value for item in TriggerEventType}:
        raise InvalidCommandError('Событие триггера не поддерживается.', details={'reason': 'invalid_event_type'})
    return {'cron_expr': None, 'interval_seconds': None, 'event_type': event_type, 'next_fire_at': None}


def build_trigger_config(  # noqa: PLR0913 - нормализация полного конфига триггера
    *,
    kind: TriggerKind | str,
    schedule_type: TriggerScheduleType | str,
    cron_expr: str | None,
    timezone: str,
    interval_seconds: int | None,
    event_type: str | None,
    payload: Mapping[str, Any] | None,
    enabled: bool,
    max_runs_per_day: int,
    now: datetime,
) -> dict[str, Any]:
    """Проверить конфигурацию и вычислить `next_fire_at`.

    Raises:
        InvalidCommandError: Некорректное расписание, payload или лимит.
    """
    kind_value = _parse_kind(kind)
    schedule_value = _parse_schedule_type(schedule_type)
    tz = _parse_timezone(timezone)
    if not isinstance(enabled, bool):
        raise InvalidCommandError('Флаг enabled должен быть булевым.')
    limit = _validate_limit(max_runs_per_day)
    try:
        normalized_payload = TriggerPayload.parse(kind_value, payload, schedule_type=schedule_value).to_dict()
    except ValueError as exc:
        _log.debug('payload триггера отклонён', extra={'reason': 'invalid_payload'})
        raise InvalidCommandError(str(exc), details={'reason': 'invalid_payload'}) from exc
    if schedule_value is TriggerScheduleType.CRON:
        schedule = _cron_schedule(
            cron_expr,
            interval_seconds=interval_seconds,
            event_type=event_type,
            timezone=tz,
            now=now,
        )
    elif schedule_value is TriggerScheduleType.INTERVAL:
        schedule = _interval_schedule(interval_seconds, cron_expr=cron_expr, event_type=event_type, now=now)
    else:
        schedule = _event_schedule(event_type, cron_expr=cron_expr, interval_seconds=interval_seconds)
    return {
        'kind': kind_value,
        'schedule_type': schedule_value,
        'timezone': tz,
        'payload': normalized_payload,
        'enabled': enabled,
        'max_runs_per_day': limit,
        **schedule,
    }


class CreateTriggerUseCase:
    """Создать триггер владельца с проверкой лимита и расписания."""

    def __init__(
        self,
        *,
        repository: UserTriggerRepositoryPort,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сценарий."""
        self._repository = repository
        self._clock = clock or utc_now
        self._id_factory = id_factory or new_trigger_id

    async def execute(self, command: CreateTriggerCommand) -> TriggerView:
        """Проверить команду, создать триггер и вернуть проекцию."""
        actor = _require_user(command.user_id)
        now = self._clock()
        config = build_trigger_config(
            kind=command.kind,
            schedule_type=command.schedule_type,
            cron_expr=command.cron_expr,
            timezone=command.timezone,
            interval_seconds=command.interval_seconds,
            event_type=command.event_type,
            payload=command.payload,
            enabled=command.enabled,
            max_runs_per_day=command.max_runs_per_day,
            now=now,
        )
        count = await self._repository.count_for_user(user_id=actor)
        if count >= MAX_TRIGGERS_PER_USER:
            raise InvalidCommandError(
                'Достигнут лимит триггеров пользователя.',
                details={'reason': 'trigger_limit_reached', 'limit': MAX_TRIGGERS_PER_USER},
            )
        trigger = UserTrigger(
            trigger_id=self._id_factory(),
            user_id=actor,
            name=_validate_name(command.name),
            created_at=now,
            updated_at=now,
            **config,
        )
        created = await self._repository.create(trigger)
        _log.info(
            'триггер создан',
            extra={
                'user_id': actor,
                'trigger_id': created.trigger_id,
                'kind': created.kind.value,
                'schedule_type': created.schedule_type.value,
            },
        )
        return TriggerView.from_trigger(created)


class UpdateTriggerUseCase:
    """Заменить конфигурацию триггера владельца."""

    def __init__(
        self,
        *,
        repository: UserTriggerRepositoryPort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий."""
        self._repository = repository
        self._clock = clock or utc_now

    async def execute(self, command: UpdateTriggerCommand) -> TriggerView:
        """Обновить свой триггер; чужой неотличим от отсутствующего."""
        actor = _require_user(command.user_id)
        trigger_id = _require_trigger_id(command.trigger_id)
        existing = await self._repository.get_for_user(user_id=actor, trigger_id=trigger_id)
        if existing is None:
            raise NotFoundError('Триггер не найден.', details={'trigger_id': trigger_id})
        now = self._clock()
        config = build_trigger_config(
            kind=command.kind,
            schedule_type=command.schedule_type,
            cron_expr=command.cron_expr,
            timezone=command.timezone,
            interval_seconds=command.interval_seconds,
            event_type=command.event_type,
            payload=command.payload,
            enabled=command.enabled,
            max_runs_per_day=command.max_runs_per_day,
            now=now,
        )
        updated = UserTrigger(
            trigger_id=existing.trigger_id,
            user_id=actor,
            name=_validate_name(command.name),
            last_fired_at=existing.last_fired_at,
            consecutive_failures=0,
            created_at=existing.created_at,
            updated_at=now,
            **config,
        )
        stored = await self._repository.update(updated)
        if stored is None:
            raise NotFoundError('Триггер не найден.', details={'trigger_id': trigger_id})
        _log.info(
            'триггер изменён',
            extra={'user_id': actor, 'trigger_id': stored.trigger_id, 'schedule_type': stored.schedule_type.value},
        )
        return TriggerView.from_trigger(stored)


class ToggleTriggerUseCase:
    """Включить или выключить триггер владельца."""

    def __init__(
        self,
        *,
        repository: UserTriggerRepositoryPort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий."""
        self._repository = repository
        self._clock = clock or utc_now

    async def execute(self, command: ToggleTriggerCommand) -> TriggerView:
        """Переключить флаг и пересчитать расписание при включении."""
        actor = _require_user(command.user_id)
        trigger_id = _require_trigger_id(command.trigger_id)
        if not isinstance(command.enabled, bool):
            raise InvalidCommandError('Флаг enabled должен быть булевым.')
        existing = await self._repository.get_for_user(user_id=actor, trigger_id=trigger_id)
        if existing is None:
            raise NotFoundError('Триггер не найден.', details={'trigger_id': trigger_id})
        now = self._clock()
        next_fire_at = existing.next_fire_at
        consecutive_failures = existing.consecutive_failures
        if command.enabled:
            consecutive_failures = 0
            if existing.schedule_type is TriggerScheduleType.CRON and existing.cron_expr:
                try:
                    next_fire_at = next_cron_fire(existing.cron_expr, now, existing.timezone)
                except ScheduleError as exc:
                    raise InvalidCommandError(str(exc), details={'reason': 'invalid_cron'}) from exc
            elif existing.schedule_type is TriggerScheduleType.INTERVAL and existing.interval_seconds:
                next_fire_at = next_interval_fire(now, existing.interval_seconds)
            else:
                next_fire_at = None
        updated = replace(
            existing,
            enabled=command.enabled,
            next_fire_at=next_fire_at,
            consecutive_failures=consecutive_failures,
            updated_at=now,
        )
        stored = await self._repository.update(updated)
        if stored is None:
            raise NotFoundError('Триггер не найден.', details={'trigger_id': trigger_id})
        _log.info(
            'триггер переключён',
            extra={'user_id': actor, 'trigger_id': stored.trigger_id, 'enabled': stored.enabled},
        )
        return TriggerView.from_trigger(stored)


class DeleteTriggerUseCase:
    """Удалить триггер владельца."""

    def __init__(self, *, repository: UserTriggerRepositoryPort) -> None:
        """Собрать сценарий."""
        self._repository = repository

    async def execute(self, *, user_id: str, trigger_id: str) -> bool:
        """Удалить свой триггер; чужой не удаляется и не раскрывается."""
        actor = _require_user(user_id)
        target = _require_trigger_id(trigger_id)
        deleted = await self._repository.delete(user_id=actor, trigger_id=target)
        if not deleted:
            raise NotFoundError('Триггер не найден.', details={'trigger_id': target})
        _log.info('триггер удалён', extra={'user_id': actor, 'trigger_id': target})
        return True


class ListTriggersQuery:
    """Список триггеров владельца."""

    def __init__(self, *, repository: UserTriggerRepositoryPort) -> None:
        """Собрать запрос."""
        self._repository = repository

    async def execute(self, command: ListTriggersCommand) -> tuple[TriggerView, ...]:
        """Вернуть проекции триггеров владельца."""
        actor = _require_user(command.user_id)
        if not 1 <= command.limit <= _MAX_LIST_LIMIT:
            raise InvalidCommandError(f'Размер списка триггеров должен быть в диапазоне 1..{_MAX_LIST_LIMIT}.')
        items = await self._repository.list_for_user(user_id=actor, limit=command.limit)
        return tuple(TriggerView.from_trigger(item) for item in items)


class GetTriggerQuery:
    """Один триггер владельца."""

    def __init__(self, *, repository: UserTriggerRepositoryPort) -> None:
        """Собрать запрос."""
        self._repository = repository

    async def execute(self, *, user_id: str, trigger_id: str) -> TriggerView:
        """Вернуть проекцию; отсутствие и чужая запись дают `NotFoundError`."""
        actor = _require_user(user_id)
        target = _require_trigger_id(trigger_id)
        trigger = await self._repository.get_for_user(user_id=actor, trigger_id=target)
        if trigger is None:
            raise NotFoundError('Триггер не найден.', details={'trigger_id': target})
        return TriggerView.from_trigger(trigger)


class UserTriggerService:
    """Прикладной фасад CRUD триггеров для UI/API composition root."""

    def __init__(
        self,
        *,
        repository: UserTriggerRepositoryPort,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать use cases поверх одного репозитория."""
        self._create = CreateTriggerUseCase(repository=repository, clock=clock, id_factory=id_factory)
        self._update = UpdateTriggerUseCase(repository=repository, clock=clock)
        self._toggle = ToggleTriggerUseCase(repository=repository, clock=clock)
        self._delete = DeleteTriggerUseCase(repository=repository)
        self._list = ListTriggersQuery(repository=repository)
        self._get = GetTriggerQuery(repository=repository)

    async def create(self, command: CreateTriggerCommand) -> TriggerView:
        """Создать триггер."""
        return await self._create.execute(command)

    async def update(self, command: UpdateTriggerCommand) -> TriggerView:
        """Обновить триггер."""
        return await self._update.execute(command)

    async def toggle(self, command: ToggleTriggerCommand) -> TriggerView:
        """Переключить триггер."""
        return await self._toggle.execute(command)

    async def delete(self, *, user_id: str, trigger_id: str) -> bool:
        """Удалить триггер."""
        return await self._delete.execute(user_id=user_id, trigger_id=trigger_id)

    async def list(self, command: ListTriggersCommand) -> tuple[TriggerView, ...]:
        """Список триггеров владельца."""
        return await self._list.execute(command)

    async def get(self, *, user_id: str, trigger_id: str) -> TriggerView:
        """Один триггер владельца."""
        return await self._get.execute(user_id=user_id, trigger_id=trigger_id)


def new_conversation_id() -> str:
    """Сгенерировать id нового разговора для `conversation_mode='new'`."""
    return f'conv_{uuid4().hex}'
