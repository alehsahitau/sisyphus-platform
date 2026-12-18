"""Возобновление остановленного HITL-запуска.

Сценарий только переставляет запуск в очередь: решения durable, а исполнение —
за worker'ом (`RunCoordinator.requeue` + `resume_payload`). Прямого исполнения
графа в процессе UI нет, поэтому resume переживает рестарт и UI, и worker'а.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.application.errors import BusyError, ForbiddenError, NotFoundError
from src.application.events import EventEnvelope, RunStatus

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from src.application.runs.coordinator import RunCoordinator

# Прикладной слой не импортирует infrastructure: namespace `src.*` подключён в setup_logging.
_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ResumeCommand:
    """Команда возобновления запуска после решения человека.

    Attributes:
        actor_user_id: Проверенный principal.
        run_id: Запуск в статусе `awaiting_decision`.
        decisions: Payload решений для `Command(resume=...)`.
        run_secrets: Кратковременные ключи MCP/LLM для продолжения; только память.
    """

    actor_user_id: str
    run_id: str
    decisions: tuple[dict[str, str], ...]
    run_secrets: dict[str, str] | None = None


class ResumeRunUseCase:
    """Поставить остановленный запуск на продолжение worker'ом."""

    def __init__(
        self,
        *,
        runs: RunCoordinator,
    ) -> None:
        """Собрать сценарий.

        Args:
            runs: Координатор durable-состояния.
        """
        self._runs = runs

    async def execute(self, command: ResumeCommand) -> AsyncGenerator[EventEnvelope, None]:
        """Зафиксировать решения и секреты, перевести запуск в `accepted`.

        Переход в очередь и кратковременные секреты resume пишутся одной
        операцией порта: если запуск уже не ждёт решения, ключи не остаются.

        Args:
            command: Команда с решениями.

        Yields:
            Ничего: события продолжения появятся в журнале после исполнения worker'ом.

        Raises:
            NotFoundError: Запуск не найден или уже не ждёт решения (гонка).
            ForbiddenError: Не владелец.
            BusyError: Запуск не ждёт решения.
        """
        record = await self._runs.get(command.run_id)
        if record is None:
            raise NotFoundError('Запуск не найден.', details={'run_id': command.run_id})
        if record.user_id != command.actor_user_id:
            raise ForbiddenError('Возобновить запуск может только его владелец.')
        if record.status is not RunStatus.AWAITING_DECISION:
            raise BusyError('Запуск не ожидает решения.', details={'status': record.status.value})

        if command.run_secrets:
            await self._runs.requeue(
                record.run_id,
                decisions=list(command.decisions),
                secrets=command.run_secrets,
            )
        else:
            await self._runs.requeue(record.run_id, decisions=list(command.decisions))
        _log.info(
            'запуск поставлен на продолжение',
            extra={
                'run_id': record.run_id,
                'user_id': record.user_id,
                'decisions': len(command.decisions),
            },
        )
        # Метод остаётся асинхронным генератором ради совместимости с UI-адаптером,
        # который читает `async for`; собственных событий у сценария нет.
        return
        yield  # pragma: no cover - событий нет


__all__ = ['ResumeCommand', 'ResumeRunUseCase']
