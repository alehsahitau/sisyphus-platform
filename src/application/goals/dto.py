"""DTO целей: создание и страница списка."""

from __future__ import annotations

from dataclasses import dataclass

from src.domain.goal import Goal, GoalArtifactType, GoalStatus

__all__ = ['CreateGoalCommand', 'GoalView']


@dataclass(frozen=True, slots=True)
class CreateGoalCommand:
    """Входные данные карточки делегирования.

    Attributes:
        user_id: Владелец из проверенного principal.
        conversation_id: Разговор, который цель сможет занять.
        agent_id: Разрешённый сервером агент.
        title: Короткое название цели.
        result_contract: Что именно должно быть подготовлено.
        profile_version: Версия профиля, на которой строится результат.
        context_ref: Нейтральная ссылка на внешний контекст цели, если есть.
        steps: Шаги плана по порядку; пусто — цель выполняется одним запуском.
    """

    user_id: str
    conversation_id: str
    agent_id: str
    title: str
    result_contract: str
    profile_version: int = 0
    context_ref: str = ''
    steps: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class GoalView:
    """Проекция цели с capability-флагами, вычисленными доменом.

    UI не повторяет правила переходов: он показывает только то, что вернул
    агрегат. Так `rejected`/`degraded` снова получают доступную отмену, а
    завершённая или удалённая цель — нет.

    Attributes:
        goal_id/title/result_contract: Поля карточки.
        status: Текущий статус.
        blocking_reason: Машинная причина паузы, деградации или отказа.
        artifact_type/artifact_ref: Ссылка на результат, если есть.
        can_start/can_decide/can_cancel: Доступность действий по доменным правилам.
    """

    goal_id: str
    title: str
    result_contract: str
    status: GoalStatus
    blocking_reason: str
    artifact_type: GoalArtifactType | None
    artifact_ref: str
    can_start: bool
    can_decide: bool
    can_cancel: bool

    @classmethod
    def from_goal(cls, goal: Goal) -> GoalView:
        """Построить проекцию из агрегата, не расширяя его прав."""
        return cls(
            goal_id=goal.goal_id,
            title=goal.title,
            result_contract=goal.result_contract,
            status=goal.status,
            blocking_reason=goal.blocking_reason,
            artifact_type=goal.artifact_type,
            artifact_ref=goal.artifact_ref,
            can_start=goal.can_transition_to(GoalStatus.RUNNING),
            can_decide=goal.can_transition_to(GoalStatus.COMPLETED),
            can_cancel=goal.can_transition_to(GoalStatus.CANCELLED),
        )
