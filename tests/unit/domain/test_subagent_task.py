"""Домен фоновых задач саб-агентов: инварианты, переходы и новые уведомления."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from src.domain.notification import (
    Notification,
    NotificationArtifactType,
    NotificationKind,
    artifact_for,
)
from src.domain.subagent_task import (
    MAX_SUBAGENT_TASK_TITLE_CHARS,
    TERMINAL_SUBAGENT_TASK_STATUSES,
    SubagentCancelSource,
    SubagentTask,
    SubagentTaskInput,
    SubagentTaskStatus,
    SubagentTaskTransitionError,
    SubagentWorkspaceAccess,
)

_NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)


def _task(**overrides: Any) -> SubagentTask:
    """Валидная активная задача первого поколения."""
    fields: dict[str, Any] = {
        'task_id': '11111111-1111-4111-8111-111111111111',
        'user_id': 'user-a',
        'parent_conversation_id': 'conv-parent',
        'parent_run_id': 'run-parent',
        'root_run_id': 'run-root',
        'task_conversation_id': 'conv-task',
        'agent_name': 'code_worker',
        'title': 'Проверить сборку',
        'workspace_access': SubagentWorkspaceAccess.EXCLUSIVE,
        'deadline_at': _NOW + timedelta(minutes=15),
        'created_at': _NOW,
        'updated_at': _NOW,
    }
    fields.update(overrides)
    return SubagentTask(**fields)


def _input(**overrides: Any) -> SubagentTaskInput:
    """Валидный вход первого поколения."""
    fields: dict[str, Any] = {
        'task_id': '11111111-1111-4111-8111-111111111111',
        'generation': 1,
        'instruction': 'Запусти тесты и опиши результат.',
        'source_run_id': 'run-parent',
        'source_tool_call_id': 'call-1',
        'created_at': _NOW,
    }
    fields.update(overrides)
    return SubagentTaskInput(**fields)


def test_stored_enums_match_storage_contract() -> None:
    """Значения статусов, workspace и источника отмены совпадают с CHECK миграции."""
    assert [item.value for item in SubagentTaskStatus] == [
        'active',
        'succeeded',
        'failed',
        'cancelled',
        'expired',
    ]
    assert [item.value for item in SubagentWorkspaceAccess] == ['none', 'artifacts', 'exclusive']
    assert [item.value for item in SubagentCancelSource] == ['model', 'user', 'cascade']
    assert set(TERMINAL_SUBAGENT_TASK_STATUSES) == {
        SubagentTaskStatus.SUCCEEDED,
        SubagentTaskStatus.FAILED,
        SubagentTaskStatus.CANCELLED,
        SubagentTaskStatus.EXPIRED,
    }


def test_active_task_defaults_are_valid() -> None:
    """Новая задача активна, первое поколение не закрыто и не доставлено."""
    task = _task()

    assert task.status is SubagentTaskStatus.ACTIVE
    assert task.generation == 1
    assert task.settled_generation == 0
    assert task.delivered_generation == 0
    assert task.is_terminal is False


@pytest.mark.parametrize('field', ['task_id', 'user_id', 'parent_run_id', 'root_run_id', 'agent_name', 'title'])
def test_empty_required_text_is_rejected(field: str) -> None:
    """Пустые идентификаторы и названия не создают полузадачу."""
    with pytest.raises(ValueError, match=field):
        _task(**{field: '   '})


def test_title_and_instruction_boundaries() -> None:
    """Заголовок ограничен 200 символами; пустая и пробельная инструкция отклоняются."""
    assert len(_task(title='x' * MAX_SUBAGENT_TASK_TITLE_CHARS).title) == MAX_SUBAGENT_TASK_TITLE_CHARS
    with pytest.raises(ValueError, match='title'):
        _task(title='x' * (MAX_SUBAGENT_TASK_TITLE_CHARS + 1))
    with pytest.raises(ValueError, match='title'):
        _task(title='   ')
    with pytest.raises(ValueError, match='instruction'):
        _input(instruction=' \n\t ')
    with pytest.raises(ValueError, match='generation'):
        _input(generation=0)


@pytest.mark.parametrize(
    ('overrides', 'message'),
    [
        ({'generation': 0}, 'generation'),
        ({'settled_generation': 2}, 'settled_generation'),
        ({'delivered_generation': 1, 'settled_generation': 0}, 'delivered_generation'),
        ({'wake_attempts': -1}, 'wake_attempts'),
        ({'status': 'active'}, 'статус'),
        ({'status': SubagentTaskStatus.SUCCEEDED}, 'finished_at'),
        (
            {'status': SubagentTaskStatus.CANCELLED, 'finished_at': _NOW, 'settled_generation': 0},
            'settled_generation',
        ),
        ({'finished_at': _NOW}, 'finished_at'),
        ({'workspace_access': 'none'}, 'workspace_access'),
        ({'cancel_source': 'deadline'}, 'источник'),
    ],
)
def test_invalid_combinations_are_rejected(overrides: dict[str, Any], message: str) -> None:
    """Поколения, терминал и закрытые перечисления проверяются при создании."""
    with pytest.raises(ValueError, match=message):
        _task(**overrides)


def test_active_and_terminal_transitions() -> None:
    """Активная задача переходит в любой терминал, терминал не перезаписывается."""
    task = _task()
    for status in TERMINAL_SUBAGENT_TASK_STATUSES:
        assert task.can_transition_to(status) is True
        settled = task.with_status(
            status,
            finished_at=_NOW + timedelta(seconds=5),
            result_run_id='run-child' if status is SubagentTaskStatus.SUCCEEDED else None,
            error_code='empty_result' if status is SubagentTaskStatus.FAILED else None,
        )
        assert settled.status is status
        assert settled.settled_generation == 1
        assert settled.finished_at == _NOW + timedelta(seconds=5)
        assert settled.can_transition_to(SubagentTaskStatus.ACTIVE) is False
        with pytest.raises(SubagentTaskTransitionError):
            settled.with_status(SubagentTaskStatus.SUCCEEDED, finished_at=_NOW + timedelta(seconds=6))


def test_reactivation_creates_next_generation_and_clears_old_terminal() -> None:
    """Уточнение завершённой задачи поднимает generation, сохраняя прежний settled."""
    finished = _task(
        status=SubagentTaskStatus.CANCELLED,
        settled_generation=1,
        delivered_generation=1,
        finished_at=_NOW + timedelta(seconds=3),
        cancel_requested_at=_NOW,
        cancel_source=SubagentCancelSource.USER,
        result_run_id='run-old',
        error_code='cancelled',
        wake_run_id='run-wake',
        wake_attempts=2,
        wake_after=_NOW,
    )

    updated = finished.with_new_generation(updated_at=_NOW + timedelta(minutes=1))

    assert updated.status is SubagentTaskStatus.ACTIVE
    assert updated.generation == 2
    assert updated.settled_generation == 1
    assert updated.delivered_generation == 1
    assert updated.finished_at is None
    assert updated.result_run_id is None
    assert updated.error_code is None
    assert updated.cancel_requested_at is None
    assert updated.cancel_source is None
    assert updated.wake_run_id is None
    assert updated.wake_attempts == 0
    assert updated.wake_after is None


def test_cancel_request_is_idempotent_and_active_only() -> None:
    """Первый источник отмены сохраняется; завершённую задачу отменить нельзя."""
    task = _task()
    first = task.with_cancel_requested(source=SubagentCancelSource.MODEL, requested_at=_NOW)
    second = first.with_cancel_requested(
        source=SubagentCancelSource.USER,
        requested_at=_NOW + timedelta(seconds=1),
    )

    assert first.cancel_source is SubagentCancelSource.MODEL
    assert second.cancel_requested_at == _NOW
    assert second.cancel_source is SubagentCancelSource.MODEL
    with pytest.raises(ValueError, match='источник'):
        task.with_cancel_requested(source='user', requested_at=_NOW)  # ty: ignore[invalid-argument-type]
    with pytest.raises(SubagentTaskTransitionError):
        _task(status=SubagentTaskStatus.SUCCEEDED, settled_generation=1, finished_at=_NOW).with_cancel_requested(
            source=SubagentCancelSource.USER,
            requested_at=_NOW,
        )


def test_delivery_generation_is_monotonic_and_bounded_by_settled() -> None:
    """ACK не превышает закрытое поколение и не откатывает отметку назад."""
    active = _task()
    with pytest.raises(ValueError, match='незакрытое'):
        active.with_delivered_generation(1)

    settled = _task(
        status=SubagentTaskStatus.SUCCEEDED,
        settled_generation=1,
        finished_at=_NOW,
    )
    delivered = settled.with_delivered_generation(1)
    assert delivered.delivered_generation == 1
    assert delivered.with_delivered_generation(1) is delivered
    with pytest.raises(ValueError, match='generation'):
        delivered.with_delivered_generation(0)
    with pytest.raises(ValueError, match='generation'):
        delivered.with_delivered_generation(True)


def test_subagent_notification_kind_maps_to_task_artifact() -> None:
    """Новый вид уведомления закреплён за артефактом задачи саб-агента."""
    assert NotificationKind.SUBAGENT_TASK_READY.value == 'subagent_task_ready'
    assert NotificationArtifactType.SUBAGENT_TASK.value == 'subagent_task'
    assert artifact_for(NotificationKind.SUBAGENT_TASK_READY) is NotificationArtifactType.SUBAGENT_TASK

    notification = Notification(
        notification_id='ntf-subagent',
        user_id='user-a',
        kind=NotificationKind.SUBAGENT_TASK_READY,
        artifact_type=NotificationArtifactType.SUBAGENT_TASK,
        artifact_id='11111111-1111-4111-8111-111111111111',
        created_at=_NOW,
    )
    assert notification.artifact_type is NotificationArtifactType.SUBAGENT_TASK
    with pytest.raises(ValueError, match='ведёт к'):
        replace(notification, artifact_type=NotificationArtifactType.GOAL)
