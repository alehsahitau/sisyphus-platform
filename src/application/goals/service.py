"""Сценарии цели: карточка, переходы, артефакт и решение пользователя.

Владелец всегда проверяется здесь: репозиторий отдаёт запись по id, но чужой
идентификатор превращается в единый `NotFoundError`, а не в подтверждение
существования. Артефакт проверяется отдельным портом до перевода цели на ревью.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.errors import ForbiddenError, InvalidCommandError, NotFoundError, VersionConflictError
from src.domain.goal import Goal, GoalStatus, GoalStep, GoalTransitionError

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.goals.artifact import GoalArtifactPort
    from src.application.goals.dto import CreateGoalCommand
    from src.application.goals.notifier import GoalNotifierPort
    from src.application.goals.ports import GoalRepositoryPort
    from src.domain.goal import GoalArtifactType

__all__ = ['GoalService']

_log = logging.getLogger(__name__)


def _require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь цели.')
    return user_id.strip()


class GoalService:
    """Создание цели и все её переходы."""

    def __init__(
        self,
        *,
        repository: GoalRepositoryPort,
        artifacts: GoalArtifactPort,
        conversations: ConversationRepositoryPort,
        notifier: GoalNotifierPort | None = None,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            repository: Хранилище целей.
            artifacts: Проверка существования артефакта у владельца.
            conversations: Разговоры для проверки владельца при создании цели.
            notifier: Канал уведомления о готовности цели.
            clock: Источник времени.
            id_factory: Генератор идентификатора цели.
        """
        self._repository = repository
        self._artifacts = artifacts
        self._conversations = conversations
        self._notifier = notifier
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: f'goal_{uuid4().hex}')

    async def _owned(self, goal_id: str, actor: str) -> Goal:
        """Вернуть цель владельца или единый отказ."""
        goal = await self._repository.get(str(goal_id or '').strip())
        if goal is None or goal.user_id != actor:
            raise NotFoundError('Цель не найдена.', details={'goal_id': goal_id})
        return goal

    async def _save(self, goal: Goal, *, expected: GoalStatus) -> Goal:
        """Сохранить переход и обновить время изменения."""
        updated = replace(goal, updated_at=self._clock())
        try:
            return await self._repository.save(updated, expected_status=expected)
        except GoalTransitionError as exc:  # pragma: no cover - агрегат уже проверил переход
            raise VersionConflictError(str(exc)) from exc

    async def create(self, command: CreateGoalCommand) -> Goal:
        """Создать цель в статусе `draft`.

        Сохраняет новую цель в репозитории и пишет событие в лог.

        Raises:
            InvalidCommandError: Если владелец не указан или карточка неполная.
            VersionConflictError: Если у разговора уже есть открытая цель.
        """
        actor = _require_user(command.user_id)
        conversation = str(command.conversation_id or '').strip()
        agent = str(command.agent_id or '').strip()
        title = str(command.title or '').strip()
        contract = str(command.result_contract or '').strip()
        if not conversation or not agent or not title or not contract:
            raise InvalidCommandError('Карточка цели заполнена не полностью.')
        existing_conversation = await self._conversations.get(conversation)
        if existing_conversation is not None and existing_conversation.user_id != actor:
            _log.warning(
                'цель отклонена: разговор принадлежит другому пользователю',
                extra={'user_id': actor, 'conversation_id': conversation},
            )
            raise ForbiddenError('Разговор принадлежит другому пользователю.')
        if await self._repository.find_open_by_conversation(conversation) is not None:
            raise VersionConflictError('В разговоре уже есть открытая цель.')
        now = self._clock()
        goal = Goal(
            goal_id=self._id_factory(),
            user_id=actor,
            conversation_id=conversation,
            agent_id=agent,
            title=title,
            result_contract=contract,
            profile_version=max(int(command.profile_version or 0), 0),
            context_ref=str(command.context_ref or '').strip(),
            steps=tuple(
                GoalStep(content=str(step).strip(), status='pending') for step in command.steps if str(step).strip()
            ),
            created_at=now,
            updated_at=now,
        )
        created = await self._repository.create(goal)
        _log.info('цель создана', extra={'goal_id': created.goal_id, 'user_id': actor})
        return created

    async def start(self, *, user_id: str, goal_id: str) -> Goal:
        """Перевести цель в `running`; вызывается вместе с выпуском запуска.

        Сохраняет переход статуса и обновляет время изменения.

        Raises:
            InvalidCommandError: Владелец не указан или бюджет цели исчерпан.
            NotFoundError: Цель не найдена или чужая.
            VersionConflictError: Переход недопустим или статус изменился между чтением и записью.
        """
        actor = _require_user(user_id)
        goal = await self._owned(goal_id, actor)
        if goal.budget.exhausted():
            raise InvalidCommandError('Бюджет цели исчерпан.')
        return await self._save(goal.with_status(GoalStatus.RUNNING), expected=goal.status)

    async def attach_artifact(
        self,
        *,
        user_id: str,
        goal_id: str,
        artifact_type: GoalArtifactType,
        artifact_ref: str,
        artifact_version: int,
    ) -> Goal:
        """Привязать существующий артефакт к цели без смены статуса.

        Сохраняет артефакт и время изменения; статус цели не меняется.

        Raises:
            InvalidCommandError: Владелец не указан.
            ValueError: Ссылка на артефакт неполная.
            NotFoundError: Цель не найдена или чужая.
            VersionConflictError: Статус изменился между чтением и записью.
        """
        actor = _require_user(user_id)
        goal = await self._owned(goal_id, actor)
        updated = goal.with_artifact(
            artifact_type=artifact_type,
            artifact_ref=artifact_ref,
            artifact_version=artifact_version,
        )
        return await self._save(updated, expected=goal.status)

    async def submit_for_review(self, *, user_id: str, goal_id: str) -> Goal:
        """Проверить артефакт и отправить цель на решение пользователя.

        Переводит цель в `awaiting_review`, сохраняет переход и уведомляет
        владельца; сбой канала уведомлений не отменяет переход.

        Raises:
            InvalidCommandError: Владелец не указан или артефакт не привязан/не найден у владельца.
            NotFoundError: Цель не найдена или чужая.
            VersionConflictError: Переход недопустим или статус изменился между чтением и записью.
        """
        actor = _require_user(user_id)
        goal = await self._owned(goal_id, actor)
        if not goal.has_artifact or goal.artifact_type is None:
            raise InvalidCommandError('У цели нет проверяемого артефакта.')
        exists = await self._artifacts.exists(
            user_id=actor,
            artifact_type=goal.artifact_type,
            artifact_ref=goal.artifact_ref,
            version=goal.artifact_version,
        )
        if not exists:
            raise InvalidCommandError('Артефакт цели не найден.', details={'goal_id': goal.goal_id})
        reviewed = await self._save(goal.with_status(GoalStatus.AWAITING_REVIEW), expected=goal.status)
        await self._notify_ready(reviewed)
        return reviewed

    async def _notify_ready(self, goal: Goal) -> None:
        """Сообщить о готовности цели; сбой канала не отменяет переход."""
        if self._notifier is None:
            return
        try:
            await self._notifier.goal_ready(user_id=goal.user_id, goal_id=goal.goal_id)
        except Exception as exc:  # noqa: BLE001 - уведомление не должно отменять ревью
            _log.warning(
                'уведомление о готовности цели не отправлено',
                extra={'goal_id': goal.goal_id, 'error_type': type(exc).__name__},
            )

    async def accept(self, *, user_id: str, goal_id: str) -> Goal:
        """Завершить цель решением пользователя.

        Сохраняет статус `completed` и время решения.

        Raises:
            InvalidCommandError: Владелец не указан.
            NotFoundError: Цель не найдена или чужая.
            VersionConflictError: Переход недопустим или статус изменился между чтением и записью.
        """
        actor = _require_user(user_id)
        goal = await self._owned(goal_id, actor)
        completed = replace(goal.with_status(GoalStatus.COMPLETED), decided_at=self._clock())
        return await self._save(completed, expected=goal.status)

    async def reject(self, *, user_id: str, goal_id: str, reason: str) -> Goal:
        """Отклонить результат с причиной; повторная итерация — отдельный шаг.

        Сохраняет статус `rejected`, причину и время решения.

        Raises:
            InvalidCommandError: Владелец не указан.
            NotFoundError: Цель не найдена или чужая.
            VersionConflictError: Переход недопустим или статус изменился между чтением и записью.
        """
        actor = _require_user(user_id)
        goal = await self._owned(goal_id, actor)
        rejected = replace(
            goal.with_status(GoalStatus.REJECTED, reason=str(reason or '').strip() or 'rejected'),
            decided_at=self._clock(),
        )
        return await self._save(rejected, expected=goal.status)

    async def pause(self, *, user_id: str, goal_id: str, reason: str) -> Goal:
        """Приостановить цель: нет доступа, бюджета или устарела версия входа.

        Сохраняет статус `paused` и машинную причину.

        Raises:
            InvalidCommandError: Владелец не указан.
            NotFoundError: Цель не найдена или чужая.
            VersionConflictError: Переход недопустим или статус изменился между чтением и записью.
        """
        actor = _require_user(user_id)
        goal = await self._owned(goal_id, actor)
        return await self._save(goal.with_status(GoalStatus.PAUSED, reason=reason or 'paused'), expected=goal.status)

    async def resume(self, *, user_id: str, goal_id: str) -> Goal:
        """Вернуть приостановленную цель в работу.

        Сохраняет статус `running`; артефакт и шаги не меняются.

        Raises:
            InvalidCommandError: Владелец не указан.
            NotFoundError: Цель не найдена или чужая.
            VersionConflictError: Переход недопустим или статус изменился между чтением и записью.
        """
        actor = _require_user(user_id)
        goal = await self._owned(goal_id, actor)
        return await self._save(goal.with_status(GoalStatus.RUNNING), expected=goal.status)

    async def complete_current_step(self, *, user_id: str, goal_id: str) -> str | None:
        """Закрыть текущий шаг и вернуть следующий; `None` — шагов больше нет.

        Вызывается после успешного запуска без артефакта: многошаговая цель
        продолжает работу, одношаговая приостанавливается вызывающим слоем.
        При наличии следующего шага сохраняет его перевод в `in_progress`.

        Raises:
            InvalidCommandError: Владелец не указан.
            NotFoundError: Цель не найдена или чужая.
            VersionConflictError: Статус изменился между чтением и записью.
        """
        actor = _require_user(user_id)
        goal = await self._owned(goal_id, actor)
        if not goal.steps:
            return None
        steps = list(goal.steps)
        current = next((index for index, step in enumerate(steps) if step.status != 'completed'), None)
        if current is None:
            return None
        steps[current] = replace(steps[current], status='completed')
        following = next((index for index, step in enumerate(steps) if step.status == 'pending'), None)
        if following is not None:
            steps[following] = replace(steps[following], status='in_progress')
        updated = replace(goal, steps=tuple(steps), updated_at=self._clock())
        await self._save(updated, expected=goal.status)
        return steps[following].content if following is not None else None

    async def cancel(self, *, user_id: str, goal_id: str) -> Goal:
        """Отменить цель; дочерние запуски останавливаются кооперативно.

        Сохраняет терминальный статус `cancelled`.

        Raises:
            InvalidCommandError: Владелец не указан.
            NotFoundError: Цель не найдена или чужая.
            VersionConflictError: Переход недопустим или статус изменился между чтением и записью.
        """
        actor = _require_user(user_id)
        goal = await self._owned(goal_id, actor)
        return await self._save(goal.with_status(GoalStatus.CANCELLED), expected=goal.status)
