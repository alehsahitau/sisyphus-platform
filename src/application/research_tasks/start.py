"""Запуск фоновой исследовательской задачи через обычный durable-запуск.

Сценарий двухфазный: сначала создаётся карточка задачи, затем принимается
durable run с ключом идемпотентности `research:<task_id>` и классом исполнения
`research`. При немедленном отказе приёма карточка компенсируется в
`failed(accept_failed)`, а сверка закрывает задачи, оставшиеся `queued` без
запуска после падения процесса.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.errors import ApplicationError, InternalApplicationError, InvalidCommandError
from src.application.research_tasks.dto import ResearchTaskView
from src.application.runs.turn import MAX_TURN_PROMPT_CHARS
from src.application.shared.dto import SubmitTurnCommand
from src.domain.research_task import RESEARCH_AGENT_ID, ResearchTask, ResearchTaskStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.research_tasks.ports import ResearchTaskRepositoryPort
    from src.application.runs.turn import AcceptTurnUseCase

__all__ = ['StartResearchTaskUseCase']

_log = logging.getLogger(__name__)


def _require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь исследовательской задачи.')
    return user_id.strip()


class StartResearchTaskUseCase:
    """Создать карточку исследования и принять связанный durable-запуск."""

    def __init__(
        self,
        *,
        tasks: ResearchTaskRepositoryPort,
        accept_turn: AcceptTurnUseCase,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
        conversation_id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            tasks: Хранилище исследовательских задач.
            accept_turn: Приём обычного durable-хода.
            clock: Источник времени.
            id_factory: Генератор идентификатора задачи.
            conversation_id_factory: Генератор скрытого разговора.
        """
        self._tasks = tasks
        self._accept_turn = accept_turn
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: f'research_{uuid4().hex}')
        self._conversation_id_factory = conversation_id_factory or (lambda: f'conv_{uuid4().hex}')

    async def execute(self, *, user_id: str, title: str, question: str) -> ResearchTaskView:
        """Создать задачу и принять её durable-запуск.

        Raises:
            InvalidCommandError: Пустой пользователь, название или вопрос.
            ApplicationError: Приём запуска отклонён; задача переведена в
                `failed(accept_failed)`.
        """
        actor = _require_user(user_id)
        task_title = str(title or '').strip()
        task_question = str(question or '').strip()
        if not task_title or not task_question:
            raise InvalidCommandError('Карточка исследования заполнена не полностью.')
        if len(task_question) > MAX_TURN_PROMPT_CHARS:
            raise InvalidCommandError(
                f'Вопрос исследования длиннее {MAX_TURN_PROMPT_CHARS} символов: сократите его.',
                details={'reason': 'text_too_long', 'limit': MAX_TURN_PROMPT_CHARS},
            )
        now = self._clock()
        conversation_id = self._conversation_id_factory()
        task = ResearchTask(
            research_task_id=self._id_factory(),
            user_id=actor,
            title=task_title,
            question=task_question,
            agent_id=RESEARCH_AGENT_ID,
            status=ResearchTaskStatus.QUEUED,
            conversation_id=conversation_id,
            created_at=now,
            updated_at=now,
        )
        created = await self._tasks.create(task)
        if created.user_id != actor:
            # Совпадение id у чужой задачи не должно отдавать её карточку.
            raise InvalidCommandError('Идентификатор исследовательской задачи уже занят.')
        if created.run_id:
            return ResearchTaskView.from_task(created)
        command = SubmitTurnCommand(
            user_id=actor,
            # Системный агент закреплён сервером; обычная роль пользователя не
            # может выбрать его через `modes`/`command`.
            user_role='system',
            conversation_id=created.conversation_id or conversation_id,
            thread_id=created.conversation_id or conversation_id,
            prompt=task_question,
            modes={'agent': RESEARCH_AGENT_ID},
            idempotency_key=f'research:{created.research_task_id}',
            execution_class='research',
        )
        try:
            run = await self._accept_turn.execute(command)
            attached = await self._tasks.attach_run(
                research_task_id=created.research_task_id,
                run_id=run.run_id,
                conversation_id=command.conversation_id,
                now=self._clock(),
            )
        except Exception as exc:
            await self._compensate_accept_failure(created)
            _log.warning(
                'запуск исследовательской задачи не принят',
                extra={
                    'research_task_id': created.research_task_id,
                    'user_id': actor,
                    'error_type': type(exc).__name__,
                },
            )
            if isinstance(exc, ApplicationError):
                raise
            raise InternalApplicationError('Не удалось запустить исследовательскую задачу.') from exc
        _log.info(
            'исследовательская задача запущена',
            extra={
                'research_task_id': attached.research_task_id,
                'user_id': actor,
                'run_id': attached.run_id,
                'status': attached.status.value,
            },
        )
        return ResearchTaskView.from_task(attached)

    async def _compensate_accept_failure(self, task: ResearchTask) -> None:
        """Перевести карточку в `failed(accept_failed)`, не маскируя исходную ошибку."""
        current = await self._tasks.get(task.research_task_id)
        if current is None or current.is_terminal:
            return
        try:
            failed = replace(
                current.with_status(ResearchTaskStatus.FAILED, error_code='accept_failed'),
                updated_at=self._clock(),
            )
            await self._tasks.save(failed, expected_status=current.status)
        except Exception as exc:  # noqa: BLE001 - компенсация не должна подменять исходный отказ
            _log.warning(
                'карточка исследования не отмечена failed',
                extra={
                    'research_task_id': task.research_task_id,
                    'error_type': type(exc).__name__,
                },
            )
