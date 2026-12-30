"""In-process адаптер фоновых задач для benchmark-wrapper и тестов без БД.

Задачи исполняются `asyncio`-корутинами через переданный `runner`; состояние
живёт только в памяти процесса. Продуктовые пути этот адаптер не используют:
он нужен локальному benchmark-контуру и unit-тестам middleware.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from src.agent_core.agents.async_subagents import (
    SubagentTaskError,
    TaskHandle,
    TaskOutcome,
    TaskSnapshot,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

__all__ = ['LocalSubagentTaskAdapter']

_log = get_logger(__name__)

_DEFAULT_CHECK_CHUNK_CHARS = 20_000
_DEFAULT_RESULT_MESSAGE_CHARS = 6000
_MAX_LIST_TASKS = 20
_MAX_TITLE_CHARS = 200


@dataclass(slots=True)
class _LocalTask:
    """Состояние локальной задачи в памяти."""

    task_id: str
    agent_name: str
    title: str
    instruction: str
    tool_call_id: str
    generation: int = 1
    status: str = 'running'
    result_text: str = ''
    caveat: str = ''
    error_code: str | None = None
    delivered_generation: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    finished_at: datetime | None = None
    asyncio_task: asyncio.Task[None] | None = None


class LocalSubagentTaskAdapter:
    """Локальный `SubagentTaskPort` поверх `asyncio`-задач и callback-исполнителя."""

    def __init__(
        self,
        *,
        runner: Callable[[str, str], Awaitable[str]],
        clock: Callable[[], datetime] | None = None,
        check_chunk_chars: int = _DEFAULT_CHECK_CHUNK_CHARS,
        result_message_chars: int = _DEFAULT_RESULT_MESSAGE_CHARS,
    ) -> None:
        """Собрать адаптер.

        Args:
            runner: Асинхронный исполнитель `(agent_name, instruction) -> text`.
            clock: Источник времени.
            check_chunk_chars: Предел текста за один `check`.
            result_message_chars: Предел выдержки результата в `TaskOutcome`.
        """
        self._runner = runner
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._check_chunk_chars = max(1, int(check_chunk_chars))
        self._result_message_chars = max(1, int(result_message_chars))
        self._tasks: dict[str, _LocalTask] = {}
        self._by_tool_call: dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def start(self, *, agent: str, instruction: str, tool_call_id: str) -> TaskHandle:
        """Запустить локальную задачу; повтор tool call идемпотентен."""
        agent_name = agent.strip()
        text = instruction.strip()
        call_id = tool_call_id.strip()
        if not agent_name or not text or not call_id:
            raise SubagentTaskError(
                'invalid_request',
                'Не указаны тип, инструкция или идентификатор вызова задачи.',
                next_action='Проверь аргументы вызова.',
            )
        async with self._lock:
            existing_id = self._by_tool_call.get(call_id)
            if existing_id is not None:
                existing = self._tasks.get(existing_id)
                if existing is not None:
                    if existing.agent_name != agent_name or existing.instruction != text:
                        raise SubagentTaskError(
                            'invalid_request',
                            'Вызов инструмента уже связан с другой задачей.',
                            next_action='Повтори с тем же содержимым или новым вызовом.',
                        )
                    return self._handle(existing)
            task_id = f'local-{uuid4().hex}'
            task = _LocalTask(
                task_id=task_id,
                agent_name=agent_name,
                title=_title_from_instruction(text),
                instruction=text,
                tool_call_id=call_id,
                created_at=self._clock(),
            )
            self._tasks[task_id] = task
            self._by_tool_call[call_id] = task_id
            self._spawn(task)
            return self._handle(task)

    async def check(self, *, task_id: str, offset: int) -> TaskSnapshot:
        """Вернуть статус и фрагмент результата локальной задачи."""
        if offset < 0:
            raise SubagentTaskError(
                'invalid_request',
                'Смещение результата должно быть неотрицательным.',
                next_action='Передай offset >= 0.',
            )
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise _not_found()
            return self._snapshot(task, offset=offset)

    async def update(self, *, task_id: str, instruction: str, tool_call_id: str) -> TaskHandle:
        """Добавить поколение инструкции и перезапустить локальную задачу."""
        text = instruction.strip()
        call_id = tool_call_id.strip()
        if not text or not call_id:
            raise SubagentTaskError(
                'invalid_request',
                'Не указаны инструкция или идентификатор вызова.',
                next_action='Проверь аргументы вызова.',
            )
        old_task: asyncio.Task[None] | None = None
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise _not_found()
            old_task = task.asyncio_task
            task.generation += 1
            task.instruction = text
            task.tool_call_id = call_id
            task.status = 'running'
            task.result_text = ''
            task.caveat = ''
            task.error_code = None
            task.finished_at = None
            self._by_tool_call[call_id] = task_id
            self._spawn(task)
            handle = self._handle(task)
        if old_task is not None and not old_task.done():
            old_task.cancel()
        return handle

    async def cancel(self, *, task_id: str) -> TaskSnapshot:
        """Отменить локальную задачу; модель сразу знает об отмене."""
        old_task: asyncio.Task[None] | None = None
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise _not_found()
            if task.status == 'running':
                task.status = 'cancelled'
                task.finished_at = self._clock()
                task.delivered_generation = task.generation
                old_task = task.asyncio_task
            snapshot = self._snapshot(task)
        if old_task is not None and not old_task.done():
            old_task.cancel()
        return snapshot

    async def list(self, *, status: str | None) -> tuple[TaskSnapshot, ...]:
        """Вернуть до 20 локальных задач без текстов результатов."""
        wanted = status.strip().lower() if status else None
        async with self._lock:
            items = [task for task in self._tasks.values() if wanted is None or task.status == wanted]
            items.sort(key=lambda item: (item.created_at, item.task_id))
            return tuple(self._snapshot(task, include_result=False) for task in items[:_MAX_LIST_TASKS])

    async def pending_outcomes(self, *, limit: int) -> tuple[TaskOutcome, ...]:
        """Вернуть готовые недоставленные исходы локальных задач."""
        async with self._lock:
            items = [
                task
                for task in self._tasks.values()
                if task.status != 'running' and task.delivered_generation < task.generation
            ]
            items.sort(key=lambda item: (item.finished_at or item.created_at, item.task_id))
            return tuple(
                TaskOutcome(
                    task_id=task.task_id,
                    generation=task.generation,
                    agent_name=task.agent_name,
                    title=task.title,
                    status=task.status,
                    caveat=task.caveat,
                    error_code=task.error_code,
                    result_excerpt=task.result_text[: self._result_message_chars],
                )
                for task in items[: max(1, int(limit))]
            )

    async def acknowledge(self, *, deliveries: Mapping[str, int]) -> None:
        """Монотонно подтвердить доставку поколений."""
        if not deliveries:
            return
        async with self._lock:
            for task_id, generation in deliveries.items():
                task = self._tasks.get(str(task_id))
                if task is None:
                    continue
                if isinstance(generation, bool) or not isinstance(generation, int):
                    continue
                if generation < 1 or generation > task.generation:
                    continue
                task.delivered_generation = max(task.delivered_generation, generation)

    async def wait_for_tasks(self, *, timeout_sec: float | None = None) -> None:
        """Дождаться активных локальных задач; по таймауту отменить и поднять ошибку."""
        async with self._lock:
            active = [
                task.asyncio_task
                for task in self._tasks.values()
                if task.status == 'running' and task.asyncio_task is not None and not task.asyncio_task.done()
            ]
        if not active:
            return
        _done, pending = await asyncio.wait(active, timeout=timeout_sec)
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            raise TimeoutError('локальные фоновые задачи не завершились вовремя')

    def has_active_tasks(self) -> bool:
        """Есть ли ещё исполняющиеся локальные задачи."""
        return any(task.status == 'running' for task in self._tasks.values())

    def has_pending_outcomes(self) -> bool:
        """Есть ли готовые, но ещё не доставленные исходы."""
        return any(
            task.status != 'running' and task.delivered_generation < task.generation for task in self._tasks.values()
        )

    async def shutdown(self) -> None:
        """Отменить активные задачи (очистка benchmark/теста)."""
        active = [
            task.asyncio_task
            for task in self._tasks.values()
            if task.asyncio_task is not None and not task.asyncio_task.done()
        ]
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)

    def _spawn(self, task: _LocalTask) -> None:
        """Запустить корутину исполнения поколения (вызывается под lock)."""
        task.asyncio_task = asyncio.create_task(
            self._run(task.task_id, task.generation, task.agent_name, task.instruction),
            name=f'local-subagent:{task.task_id}:g{task.generation}',
        )

    async def _run(self, task_id: str, generation: int, agent: str, instruction: str) -> None:
        """Исполнить задачу и записать итог, если поколение всё ещё актуально."""
        try:
            result = await self._runner(agent, instruction)
        except asyncio.CancelledError:  # observability noqa L3: отмена задачи — контрольный поток
            async with self._lock:
                task = self._tasks.get(task_id)
                if task is not None and task.generation == generation and task.status == 'running':
                    task.status = 'cancelled'
                    task.finished_at = self._clock()
            raise
        except Exception as exc:  # noqa: BLE001 - ошибка воркера становится исходом задачи
            _log.warning(
                'локальная фоновая задача завершилась ошибкой',
                extra={'task_id': task_id, 'error_type': type(exc).__name__},
            )
            async with self._lock:
                task = self._tasks.get(task_id)
                if task is not None and task.generation == generation and task.status == 'running':
                    task.status = 'error'
                    task.error_code = 'subagent_failed'
                    task.finished_at = self._clock()
            return
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is not None and task.generation == generation and task.status == 'running':
                task.status = 'success'
                task.result_text = str(result or '')
                task.finished_at = self._clock()

    def _handle(self, task: _LocalTask) -> TaskHandle:
        """Собрать краткий ответ порта."""
        return TaskHandle(
            task_id=task.task_id,
            status=task.status,
            generation=task.generation,
            queued=False,
        )

    def _snapshot(
        self,
        task: _LocalTask,
        *,
        offset: int = 0,
        include_result: bool = True,
    ) -> TaskSnapshot:
        """Собрать снимок локальной задачи."""
        text = ''
        next_offset: int | None = None
        if include_result and task.status != 'running':
            chunk = task.result_text[offset : offset + self._check_chunk_chars]
            text = chunk
            if offset + len(chunk) < len(task.result_text):
                next_offset = offset + len(chunk)
        return TaskSnapshot(
            task_id=task.task_id,
            agent_name=task.agent_name,
            title=task.title,
            status=task.status,
            generation=task.generation,
            result_text=text,
            next_offset=next_offset,
            caveat=task.caveat,
            error_code=task.error_code,
        )


def _not_found() -> SubagentTaskError:
    """Единый отказ для отсутствующей локальной задачи."""
    return SubagentTaskError(
        'not_found',
        'Фоновая задача не найдена.',
        next_action='Проверь список задач через list_async_tasks.',
    )


def _title_from_instruction(instruction: str) -> str:
    """Собрать короткое название задачи из первой строки инструкции."""
    normalized = ' '.join(instruction.split())
    if not normalized:
        return 'Фоновая задача'
    if len(normalized) <= _MAX_TITLE_CHARS:
        return normalized
    return normalized[: _MAX_TITLE_CHARS - 1].rstrip() + '…'
