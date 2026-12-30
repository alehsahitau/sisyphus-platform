"""Диспетчеризация срабатывания триггера по его виду.

Диспетчер не владеет расписанием и квотой: он получает уже проверенное
срабатывание и возвращает исход. Для `agent_prompt` создаётся обычный durable
run с классом `scheduled`; секреты подтягивает серверный приём, payload в логи
не попадает.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src.application.errors import ApplicationError, BusyError
from src.application.shared.dto import SubmitTurnCommand
from src.application.triggers.dto import DispatchOutcome
from src.domain.trigger import (
    TriggerKind,
    TriggerPayload,
    TriggerRunStatus,
    render_trigger_template,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from src.application.memory_workspace.curation import RequestMemoryCurationUseCase
    from src.application.research_tasks.start import StartResearchTaskUseCase
    from src.application.runs.turn import AcceptTurnUseCase
    from src.application.triggers.ports import SkillCurationEnqueuePort
    from src.domain.trigger import UserTrigger

__all__ = ['TriggerDispatcher']

_log = logging.getLogger(__name__)

_MEMORY_SUCCESS = frozenset({'queued', 'already_running'})
_RESEARCH_SUCCESS = frozenset({'queued', 'running'})


class TriggerDispatcher:
    """Выполнить действие триггера и вернуть типизированный исход."""

    def __init__(
        self,
        *,
        accept_turn: AcceptTurnUseCase,
        research_start: StartResearchTaskUseCase | None = None,
        memory_curation: RequestMemoryCurationUseCase | None = None,
        skill_curation: SkillCurationEnqueuePort | None = None,
        conversation_id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать диспетчер поверх прикладных сценариев."""
        self._accept_turn = accept_turn
        self._research_start = research_start
        self._memory_curation = memory_curation
        self._skill_curation = skill_curation
        self._conversation_id_factory = conversation_id_factory or (lambda: f'conv_{uuid4().hex}')

    def bind_skill_curation(self, port: SkillCurationEnqueuePort | None) -> None:
        """Подключить узкий hook курации скиллов без пересборки контейнера."""
        self._skill_curation = port

    async def dispatch(
        self,
        trigger: UserTrigger,
        *,
        scheduled_for: datetime,
        idempotency_key: str | None = None,
        new_conversation_id: str | None = None,
    ) -> DispatchOutcome:
        """Выполнить действие триггера для конкретного момента срабатывания."""
        try:
            payload = TriggerPayload.parse(trigger.kind, trigger.payload, schedule_type=trigger.schedule_type)
        except ValueError:
            _log.warning(
                'триггер содержит некорректный payload',
                extra={'user_id': trigger.user_id, 'trigger_id': trigger.trigger_id, 'error_type': 'ValueError'},
            )
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code='invalid_payload')
        if trigger.kind is TriggerKind.AGENT_PROMPT:
            return await self._dispatch_agent_prompt(
                trigger,
                payload,
                scheduled_for,
                idempotency_key=idempotency_key,
                new_conversation_id=new_conversation_id,
            )
        if trigger.kind is TriggerKind.MEMORY_CURATION:
            return await self._dispatch_memory_curation(trigger)
        if trigger.kind is TriggerKind.RESEARCH_DIGEST:
            return await self._dispatch_research(trigger, payload, scheduled_for)
        if trigger.kind is TriggerKind.SKILL_CURATION:
            return await self._dispatch_skill_curation(trigger)
        return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code='unknown_trigger_kind')

    async def _dispatch_agent_prompt(
        self,
        trigger: UserTrigger,
        payload: TriggerPayload,
        scheduled_for: datetime,
        *,
        idempotency_key: str | None = None,
        new_conversation_id: str | None = None,
    ) -> DispatchOutcome:
        """Принять durable run по шаблону промпта."""
        try:
            prompt = render_trigger_template(
                payload.prompt_template,
                trigger_name=trigger.name,
                fired_at=scheduled_for,
                timezone=trigger.timezone,
            )
        except ValueError:
            _log.warning(
                'триггер содержит некорректный шаблон промпта',
                extra={'user_id': trigger.user_id, 'trigger_id': trigger.trigger_id, 'error_type': 'ValueError'},
            )
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code='invalid_payload')
        if payload.attached_skill_slugs:
            prompt = f'{prompt}\n\nAttached skills: {", ".join(payload.attached_skill_slugs)}'
        conversation_id = (
            f'trigger-conv-{trigger.trigger_id}'
            if payload.conversation_mode == 'dedicated'
            else (new_conversation_id or self._conversation_id_factory())
        )
        command = SubmitTurnCommand(
            user_id=trigger.user_id,
            user_role='user',
            conversation_id=conversation_id,
            thread_id=conversation_id,
            prompt=prompt,
            modes={'agent': payload.agent_id},
            idempotency_key=idempotency_key or f'trigger:{trigger.trigger_id}:{scheduled_for.isoformat()}',
            execution_class='scheduled',
        )
        try:
            run = await self._accept_turn.execute(command)
        except BusyError as exc:
            _log.debug(
                'срабатывание триггера отложено: разговор занят',
                extra={
                    'user_id': trigger.user_id,
                    'trigger_id': trigger.trigger_id,
                    'conversation_id': conversation_id,
                    'error_type': type(exc).__name__,
                },
            )
            return DispatchOutcome(status=TriggerRunStatus.DEFERRED, error_code='conversation_busy')
        except ApplicationError as exc:
            _log.warning(
                'запуск по триггеру отклонён',
                extra={
                    'user_id': trigger.user_id,
                    'trigger_id': trigger.trigger_id,
                    'error_type': type(exc).__name__,
                    'code': exc.code,
                },
            )
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code=exc.code)
        except Exception as exc:  # noqa: BLE001 - сбой одного триггера не роняет цикл
            _log.error(
                'запуск по триггеру завершился ошибкой',
                extra={
                    'user_id': trigger.user_id,
                    'trigger_id': trigger.trigger_id,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code='dispatch_failed')
        return DispatchOutcome(status=TriggerRunStatus.STARTED, run_id=run.run_id)

    async def _dispatch_memory_curation(self, trigger: UserTrigger) -> DispatchOutcome:
        """Запросить ручную актуализацию памяти; выключенный куратор — пауза."""
        if self._memory_curation is None:
            return DispatchOutcome(status=TriggerRunStatus.SKIPPED_PAUSED, error_code='memory_curation_unavailable')
        try:
            result = await self._memory_curation.execute(trigger.user_id)
        except ApplicationError as exc:
            _log.warning(
                'память: запуск куратора отклонён',
                extra={
                    'user_id': trigger.user_id,
                    'trigger_id': trigger.trigger_id,
                    'error_type': type(exc).__name__,
                    'code': exc.code,
                },
            )
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code=exc.code)
        except Exception as exc:  # noqa: BLE001 - сбой не роняет цикл
            _log.error(
                'память: запуск куратора завершился ошибкой',
                extra={
                    'user_id': trigger.user_id,
                    'trigger_id': trigger.trigger_id,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code='dispatch_failed')
        outcome = str(result.outcome)
        if outcome in _MEMORY_SUCCESS:
            return DispatchOutcome(status=TriggerRunStatus.COMPLETED)
        if outcome == 'failed':
            return DispatchOutcome(
                status=TriggerRunStatus.FAILED, error_code=result.error_code or 'memory_curation_failed'
            )
        return DispatchOutcome(
            status=TriggerRunStatus.SKIPPED_PAUSED,
            error_code=result.error_code or f'memory_curation_{outcome}',
        )

    async def _dispatch_research(  # noqa: PLR0911 - явные исходы валидации, ошибок и статуса
        self,
        trigger: UserTrigger,
        payload: TriggerPayload,
        scheduled_for: datetime,
    ) -> DispatchOutcome:
        """Запустить фоновую исследовательскую задачу."""
        if self._research_start is None:
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code='research_unavailable')
        try:
            question = render_trigger_template(
                payload.question_template,
                trigger_name=trigger.name,
                fired_at=scheduled_for,
                timezone=trigger.timezone,
            )
        except ValueError:
            _log.warning(
                'триггер содержит некорректный шаблон вопроса',
                extra={'user_id': trigger.user_id, 'trigger_id': trigger.trigger_id, 'error_type': 'ValueError'},
            )
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code='invalid_payload')
        try:
            task = await self._research_start.execute(user_id=trigger.user_id, title=payload.title, question=question)
        except ApplicationError as exc:
            _log.warning(
                'исследование по триггеру отклонено',
                extra={
                    'user_id': trigger.user_id,
                    'trigger_id': trigger.trigger_id,
                    'error_type': type(exc).__name__,
                    'code': exc.code,
                },
            )
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code=exc.code)
        except Exception as exc:  # noqa: BLE001 - сбой не роняет цикл
            _log.error(
                'исследование по триггеру завершилось ошибкой',
                extra={
                    'user_id': trigger.user_id,
                    'trigger_id': trigger.trigger_id,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code='dispatch_failed')
        status_value = str(task.status)
        if status_value in _RESEARCH_SUCCESS:
            return DispatchOutcome(status=TriggerRunStatus.COMPLETED)
        if status_value == 'failed':
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code=task.error_code or 'research_failed')
        return DispatchOutcome(status=TriggerRunStatus.STARTED)

    async def _dispatch_skill_curation(self, trigger: UserTrigger) -> DispatchOutcome:
        """Поставить курацию скиллов через узкий порт или честно упасть."""
        if self._skill_curation is None:
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code='skill_curation_unavailable')
        try:
            job_id: Any = await self._skill_curation.enqueue(user_id=trigger.user_id, trigger_id=trigger.trigger_id)
        except ApplicationError as exc:
            _log.warning(
                'курация скиллов по триггеру отклонена',
                extra={
                    'user_id': trigger.user_id,
                    'trigger_id': trigger.trigger_id,
                    'error_type': type(exc).__name__,
                    'code': exc.code,
                },
            )
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code=exc.code)
        except Exception as exc:  # noqa: BLE001 - сбой не роняет цикл
            _log.error(
                'курация скиллов по триггеру завершилась ошибкой',
                extra={
                    'user_id': trigger.user_id,
                    'trigger_id': trigger.trigger_id,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code='dispatch_failed')
        if not job_id:
            return DispatchOutcome(status=TriggerRunStatus.FAILED, error_code='skill_curation_unavailable')
        return DispatchOutcome(status=TriggerRunStatus.COMPLETED)
