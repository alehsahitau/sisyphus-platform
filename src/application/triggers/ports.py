"""Порты пользовательских триггеров: хранилище и узкий hook скилл-курации."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from datetime import datetime

    from src.domain.trigger import TriggerFireState, TriggerRun, TriggerRunStatus, TriggerRunSync, UserTrigger

__all__ = ['SkillCurationEnqueuePort', 'UserTriggerRepositoryPort']


@runtime_checkable
class UserTriggerRepositoryPort(Protocol):
    """Хранилище триггеров и истории срабатываний.

    Чтение по `trigger_id` без владельца нужно только планировщику; все
    пользовательские сценарии используют owner-scoped методы.
    """

    async def create(self, trigger: UserTrigger) -> UserTrigger:
        """Сохранить триггер; конфликт имени владельца — ошибка."""
        ...

    async def get(self, trigger_id: str) -> UserTrigger | None:
        """Вернуть триггер по id без проверки владельца."""
        ...

    async def get_for_user(self, *, user_id: str, trigger_id: str) -> UserTrigger | None:
        """Вернуть триггер владельца; чужой неотличим от отсутствующего."""
        ...

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[UserTrigger, ...]:
        """Вернуть триггеры владельца от новых к старым."""
        ...

    async def count_for_user(self, *, user_id: str) -> int:
        """Вернуть число триггеров владельца."""
        ...

    async def update(self, trigger: UserTrigger) -> UserTrigger | None:
        """Сохранить конфигурацию триггера владельца."""
        ...

    async def delete(self, *, user_id: str, trigger_id: str) -> bool:
        """Удалить триггер владельца; `False`, если строки нет."""
        ...

    async def claim_due(self, *, now: datetime, limit: int) -> tuple[UserTrigger, ...]:
        """Вернуть due-триггеры и событийные кандидаты под `FOR UPDATE SKIP LOCKED`."""
        ...

    async def count_runs_between(self, *, trigger_id: str, start: datetime, end: datetime) -> int:
        """Посчитать израсходованные срабатывания в окне локального дня."""
        ...

    async def insert_run(self, run: TriggerRun) -> tuple[TriggerRun, bool]:
        """Вставить срабатывание идемпотентно по `(trigger_id, scheduled_for)`."""
        ...

    async def record_dispatch_result(  # noqa: PLR0913 - контракт записи результата срабатывания
        self,
        *,
        trigger_run_id: str,
        trigger_id: str,
        status: TriggerRunStatus,
        error_code: str | None,
        run_id: str | None,
        next_fire_at: datetime | None,
        last_fired_at: datetime | None,
        last_status: str,
        failure_delta: int,
        reset_failures: bool,
        failure_threshold: int,
        now: datetime,
    ) -> TriggerFireState | None:
        """Атомарно записать статус срабатывания и состояние расписания/ошибок."""
        ...

    async def list_run_sync_candidates(self, *, limit: int) -> tuple[TriggerRunSync, ...]:
        """Вернуть срабатывания с привязанным запуском для сверки статуса."""
        ...

    async def mark_run_awaiting(self, trigger_run_id: str, *, now: datetime) -> TriggerRun | None:
        """Перевести `started` в `awaiting_decision`."""
        ...

    async def complete_run_sync(
        self,
        *,
        trigger_run_id: str,
        trigger_id: str,
        status: TriggerRunStatus,
        error_code: str | None,
        failure_delta: int,
        reset_failures: bool,
        failure_threshold: int,
        now: datetime,
    ) -> TriggerFireState | None:
        """Закрыть активное срабатывание и обновить серию ошибок триггера."""
        ...

    async def count_completed_runs(self, *, user_id: str, since: datetime, until: datetime) -> int:
        """Посчитать завершённые не-scheduled запуски владельца в окне события."""
        ...


@runtime_checkable
class SkillCurationEnqueuePort(Protocol):
    """Узкий hook запуска курации пользовательских скиллов (подключается отдельно)."""

    async def enqueue(self, *, user_id: str, trigger_id: str) -> str | None:
        """Поставить задачу курации скиллов; вернуть id задачи или `None`."""
        ...
