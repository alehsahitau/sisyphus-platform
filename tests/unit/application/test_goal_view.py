"""`GoalView`: capability-флаги из доменных переходов, а не копия в UI."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from src.application.goals.dto import GoalView
from src.domain.goal import ARTIFACT_REMOVED_REASON, Goal, GoalStatus

_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def _goal(status: GoalStatus, *, blocking_reason: str = '') -> Goal:
    """Цель в заданном статусе; артефакт для ревью выставляется отдельным тестом."""
    return Goal(
        goal_id='goal_1',
        user_id='user-a',
        conversation_id='conv-1',
        agent_id='assistant',
        title='Вариант резюме',
        result_contract='Подготовить вариант',
        status=status,
        blocking_reason=blocking_reason,
        created_at=_NOW,
        updated_at=_NOW,
    )


@pytest.mark.parametrize(
    ('status', 'can_start', 'can_decide', 'can_cancel'),
    [
        (GoalStatus.DRAFT, True, False, True),
        (GoalStatus.RUNNING, False, False, True),
        (GoalStatus.AWAITING_REVIEW, False, True, True),
        (GoalStatus.COMPLETED, False, False, False),
        (GoalStatus.DEGRADED, False, False, True),
        (GoalStatus.REJECTED, False, False, True),
        (GoalStatus.PAUSED, True, False, True),
        (GoalStatus.CANCELLED, False, False, False),
    ],
)
def test_flags_cover_every_goal_status(
    status: GoalStatus,
    *,
    can_start: bool,
    can_decide: bool,
    can_cancel: bool,
) -> None:
    """Полнота по `GoalStatus`: UI-флаги повторяют доменные переходы."""
    view = GoalView.from_goal(_goal(status))

    assert (view.can_start, view.can_decide, view.can_cancel) == (can_start, can_decide, can_cancel)


def test_rejected_goal_with_removed_artifact_cannot_be_cancelled() -> None:
    """Удалённый артефакт закрывает цель: отмена уже невозможна."""
    view = GoalView.from_goal(_goal(GoalStatus.REJECTED, blocking_reason=ARTIFACT_REMOVED_REASON))

    assert view.can_cancel is False
