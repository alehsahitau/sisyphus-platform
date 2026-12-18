"""Порты хранения памяти (Memory v1).

Application-слой владеет политикой и state machine; адаптер обязан атомарно
выполнить замещение/активацию и optimistic locking. Иначе два подтверждения
одного слота могут создать два `active`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    from src.application.memory.dto import MemoryUserState, TimeIntent
    from src.domain.memory import MemoryRecord, ScopeType

__all__ = ['MemoryRepositoryPort']


@runtime_checkable
class MemoryRepositoryPort(Protocol):
    """Хранилище записей памяти и пользовательской ревизии/эпохи."""

    async def propose(self, record: MemoryRecord, *, expected_epoch: int | None = None) -> MemoryRecord:
        """Сохранить кандидата/эпизод (идемпотентно по source segment).

        `expected_epoch` сверяется в той же транзакции: если Forget All уже
        увеличил поколение, запись не создаётся.
        """
        ...

    async def get(self, *, user_id: str, memory_id: UUID) -> MemoryRecord | None:
        """Вернуть запись владельца (чужие записи — `None`)."""
        ...

    async def current_for_slot(
        self,
        *,
        user_id: str,
        slot_key: str,
        scope_type: ScopeType,
        scope_id: str | None,
        now: datetime,
    ) -> MemoryRecord | None:
        """Вернуть текущее active-значение слота (не истёкшее, не удалённое)."""
        ...

    async def list_records(
        self,
        *,
        user_id: str,
        include_history: bool,
        scope_type: ScopeType | None = None,
        scope_id: str | None = None,
        limit: int | None = None,
    ) -> list[MemoryRecord]:
        """Вернуть записи пользователя (по умолчанию без superseded/deleted).

        `limit` ограничивает выборку на стороне хранилища: UI не должен читать
        всю память пользователя.
        """
        ...

    async def list_context_records(
        self,
        *,
        user_id: str,
        scope_type: ScopeType | None,
        scope_id: str | None,
        now: datetime,
        limit: int,
    ) -> list[MemoryRecord]:
        """Вернуть ограниченный набор записей для pinned-проекции.

        В выборку попадают только confirmed active semantic (pinned) и
        procedural записи в применимом scope; фильтрация выполняется в
        хранилище, чтобы сборка контекста не читала всю историю памяти.
        """
        ...

    async def search(
        self,
        *,
        user_id: str,
        query: str,
        time_intent: TimeIntent,
        limit: int,
        now: datetime,
    ) -> list[MemoryRecord]:
        """Найти записи: exact slot + PostgreSQL FTS по content."""
        ...

    async def activate(
        self,
        *,
        user_id: str,
        memory_id: UUID,
        expected_revision: int | None,
        now: datetime,
    ) -> MemoryRecord:
        """Атомарно подтвердить кандидата и вытеснить active того же слота.

        Raises:
            NotFoundError: Запись не найдена/удалена.
            VersionConflictError: `expected_revision` не совпал или слот занят
                другой ревизией.
        """
        ...

    async def revise(
        self,
        *,
        user_id: str,
        memory_id: UUID,
        expected_revision: int,
        value: Any,
        content: str,
        now: datetime,
    ) -> MemoryRecord:
        """Создать новую подтверждённую ревизию и вытеснить старую."""
        ...

    async def set_pinned(self, *, user_id: str, memory_id: UUID, pinned: bool, now: datetime) -> MemoryRecord:
        """Закрепить/открепить запись (только confirmed active semantic)."""
        ...

    async def reject(self, *, user_id: str, memory_id: UUID, now: datetime) -> MemoryRecord:
        """Отклонить кандидата (active не меняется)."""
        ...

    async def delete(self, *, user_id: str, memory_id: UUID, now: datetime) -> None:
        """Мягко удалить запись и затереть content/value."""
        ...

    async def forget_all(self, *, user_id: str, now: datetime) -> None:
        """Удалить все записи и увеличить memory_epoch."""
        ...

    async def state(self, *, user_id: str) -> MemoryUserState:
        """Вернуть ревизию/эпоху пользователя."""
        ...

    async def expire(self, *, now: datetime) -> int:
        """Перевести истёкшие candidate/episodic в `expired`; вернуть число."""
        ...

    async def set_controls(
        self,
        *,
        user_id: str,
        read_paused: bool,
        write_paused: bool,
        now: datetime,
    ) -> MemoryUserState:
        """Сохранить пользовательские переключатели чтения/записи."""
        ...

    async def record_event(
        self,
        *,
        user_id: str,
        memory_id: UUID | None,
        event_type: str,
        revision: int | None,
        memory_epoch: int,
        actor: str,
        metadata: dict[str, Any] | None = None,
        now: datetime,
    ) -> None:
        """Записать аудит-событие без полного content."""
        ...

    async def record_projection_event(
        self,
        *,
        user_id: str,
        revision: int,
        memory_epoch: int,
        metadata: dict[str, Any],
        now: datetime,
    ) -> bool:
        """Записать `memory.projection.built`, только если ревизия ещё не отмечена.

        Returns:
            `True`, если событие записано; `False`, если для этой
            `(memory_epoch, revision)` событие уже есть.
        """
        ...
