"""API фоновых задач: безопасное поле view, ETag и owner-scoped отмена."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines
from tests.unit.ui_reflex.api.conftest import auth_service
from tests.unit.ui_reflex.api.write_support import (
    CONVERSATION,
    OWNER,
    CommandUseCase,
    FakeContainer,
    SessionService,
)

from src.application.conversations.dto import ConversationRecord, ConversationState, MessageRecord
from src.application.conversations.read_models import ConversationSnapshot
from src.application.conversations.snapshot import GetConversationSnapshotQuery
from src.application.conversations.state import GetConversationStateQuery
from src.application.errors import NotFoundError
from src.application.runs.dto import ConversationRunState
from src.application.subagent_tasks.dto import CancelSubagentTaskResult, SubagentTaskView
from src.domain.subagent_task import SubagentCancelSource, SubagentTask, SubagentTaskStatus, SubagentWorkspaceAccess
from src.ui_reflex.api.view import PROTOCOL_VERSION, VIEW_SCHEMA_VERSION

_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def _task(
    *,
    task_id: str = 'task-1',
    status: SubagentTaskStatus = SubagentTaskStatus.ACTIVE,
    delivered_generation: int = 0,
    cancel_requested: bool = False,
    error_code: str | None = None,
) -> SubagentTask:
    return SubagentTask(
        task_id=task_id,
        user_id='u-1',
        parent_conversation_id='c-1',
        parent_run_id='run-parent-secret',
        root_run_id='run-root-secret',
        task_conversation_id='hidden-conv-secret',
        agent_name='data_analyst',
        title='Сводка по рынку',
        workspace_access=SubagentWorkspaceAccess.ARTIFACTS,
        deadline_at=_NOW,
        status=status,
        generation=1,
        settled_generation=0 if status is SubagentTaskStatus.ACTIVE else 1,
        delivered_generation=delivered_generation,
        current_run_id=None if status is SubagentTaskStatus.ACTIVE else 'run-result-secret',
        result_run_id='run-result-secret' if status is SubagentTaskStatus.SUCCEEDED else None,
        error_code=error_code,
        cancel_requested_at=_NOW if cancel_requested else None,
        cancel_source=SubagentCancelSource.USER if cancel_requested else None,
        created_at=_NOW,
        updated_at=_NOW,
        finished_at=None if status is SubagentTaskStatus.ACTIVE else _NOW,
    )


def _view(*, status: SubagentTaskStatus = SubagentTaskStatus.ACTIVE, **overrides: Any) -> SubagentTaskView:
    return SubagentTaskView.from_task(_task(status=status, **overrides), result_excerpt='секретный текст ответа')


def _conversation() -> ConversationRecord:
    return ConversationRecord(
        conversation_id='c-1',
        user_id='u-1',
        thread_id='thread-secret',
        title='Разговор',
        agent_id='assistant',
        created_at=_NOW,
        updated_at=_NOW,
    )


def _snapshot() -> ConversationSnapshot:
    return ConversationSnapshot(
        conversation=_conversation(),
        messages=(
            MessageRecord(
                conversation_id='c-1',
                message_id='m-1',
                run_id='r-1',
                role='user',
                content='Проверь',
                seq=1,
                created_at=_NOW,
            ),
        ),
        has_more_messages=False,
        next_before_seq=None,
        message_seq=1,
        active_run=None,
        latest_run=None,
        events=(),
        next_seq=-1,
        pending_proposals=(),
        queue_count=0,
    )


class _ReadModel:
    """Read-модель с проверкой владельца и фиксированным снимком."""

    def __init__(self, *, state: ConversationState | None, snapshot: ConversationSnapshot | None) -> None:
        self._state = state
        self._snapshot = snapshot

    async def read_state(self, *, conversation_id: str, actor_user_id: str) -> ConversationState | None:
        if actor_user_id != 'u-1':
            return None
        return self._state

    async def read_snapshot(self, **_kwargs: object) -> ConversationSnapshot | None:
        return self._snapshot


class _TaskQuery:
    """Запрос списка задач: запоминает аргументы и отдаёт ответ."""

    def __init__(self, items: tuple[SubagentTaskView, ...] = ()) -> None:
        self.items = items
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> tuple[SubagentTaskView, ...]:
        self.calls.append(kwargs)
        return self.items


def _view_container(
    principal: Any,
    *,
    tasks: Any = None,
    state: ConversationState | None = None,
) -> SimpleNamespace:
    conversation_state = state or ConversationState(
        conversation_id='c-1',
        message_seq=1,
        updated_at=_NOW,
        background_tasks_active=1,
        background_tasks_undelivered=0,
        background_tasks_revision='rev-1',
    )
    model = _ReadModel(state=conversation_state, snapshot=_snapshot())
    return SimpleNamespace(
        auth_service=SimpleNamespace(resolve=auth_service(principal)),
        get_conversation_state_query=GetConversationStateQuery(read_model=cast('Any', model)),
        get_conversation_snapshot_query=GetConversationSnapshotQuery(read_model=cast('Any', model)),
        get_conversation_run_query=SimpleNamespace(execute=lambda **_kwargs: _async_value(ConversationRunState())),
        get_run_snapshot_query=SimpleNamespace(execute=lambda **_kwargs: _async_value(None)),
        list_subagent_tasks_query=tasks or _TaskQuery(),
    )


async def _async_value(value: Any) -> Any:
    return value


async def test_view_returns_safe_background_tasks_without_internal_ids(make_client, principal, auth_headers) -> None:
    """`background_tasks` содержит безопасные поля и не раскрывает скрытые id."""
    # Arrange
    tasks = _TaskQuery(
        (_view(status=SubagentTaskStatus.ACTIVE), _view(task_id='task-2', status=SubagentTaskStatus.SUCCEEDED))
    )

    # Act
    async with make_client(_view_container(principal, tasks=tasks)) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    # Assert
    assert response.status_code == 200
    body = response.json()
    assert body['schema_version'] == VIEW_SCHEMA_VERSION
    assert body['protocol_version'] == PROTOCOL_VERSION
    assert tasks.calls == [{'user_id': 'u-1', 'parent_conversation_id': 'c-1', 'limit': 20}]
    cards = body['background_tasks']
    assert len(cards) == 2
    active, done = cards
    duration_ms = active.pop('duration_ms')
    assert isinstance(duration_ms, int)
    assert duration_ms >= 0
    assert active == {
        'task_id': 'task-1',
        'title': 'Сводка по рынку',
        'agent_name': 'data_analyst',
        'agent_label': 'Аналитик данных',
        'status': 'pending',
        'status_label': 'В очереди',
        'status_tone': 'neutral',
        'workspace_access': 'artifacts',
        'error_code': '',
        'error_label': '',
        'cancel_requested': False,
        'can_cancel': True,
        'result_available': False,
        'result_undelivered': False,
        'created_at': '2026-12-12T09:00:00+00:00',
        'finished_at': None,
        'deadline_at': '2026-12-12T09:00:00+00:00',
    }
    assert done['status'] == 'success'
    assert done['status_label'] == 'Готово'
    assert done['result_available'] is True
    assert done['result_undelivered'] is True
    assert done['can_cancel'] is False
    text = json.dumps(body, ensure_ascii=False)
    for forbidden in (
        'hidden-conv-secret',
        'run-parent-secret',
        'run-root-secret',
        'run-result-secret',
        'секретный текст ответа',
        'user_id',
    ):
        assert forbidden not in text


async def test_view_background_tasks_cursor_changes_with_task_revision(make_client, principal, auth_headers) -> None:
    """Изменение ревизии задач меняет view_cursor/ETag, даже если снимок тот же."""
    # Arrange
    first = ConversationState(
        conversation_id='c-1',
        message_seq=1,
        updated_at=_NOW,
        background_tasks_active=1,
        background_tasks_revision='rev-1',
    )
    second = ConversationState(
        conversation_id='c-1',
        message_seq=1,
        updated_at=_NOW,
        background_tasks_active=0,
        background_tasks_undelivered=1,
        background_tasks_revision='rev-2',
    )

    # Act
    async with make_client(_view_container(principal, state=first)) as client:
        first_body = (await client.get('/conversations/c-1/view', headers=auth_headers)).json()
    async with make_client(_view_container(principal, state=second)) as client:
        second_response = await client.get('/conversations/c-1/view', headers=auth_headers)

    # Assert
    assert first_body['view_cursor'] != second_response.json()['view_cursor']
    assert first_body['background_tasks'] == []
    assert second_response.status_code == 200


async def test_view_cursor_changes_for_tasks_without_summary_key(make_client, principal, auth_headers) -> None:
    """При пустой сводке состояния ETag всё равно меняется вместе с задачами."""
    # Arrange
    state = ConversationState(conversation_id='c-1', message_seq=1, updated_at=_NOW)
    tasks = _TaskQuery((_view(status=SubagentTaskStatus.ACTIVE),))

    # Act
    async with make_client(_view_container(principal, tasks=tasks, state=state)) as client:
        first = (await client.get('/conversations/c-1/view', headers=auth_headers)).json()
    tasks.items = (_view(status=SubagentTaskStatus.SUCCEEDED),)
    async with make_client(_view_container(principal, tasks=tasks, state=state)) as client:
        second = (await client.get('/conversations/c-1/view', headers=auth_headers)).json()

    # Assert
    assert first['background_tasks'][0]['status'] == 'pending'
    assert second['background_tasks'][0]['status'] == 'success'
    assert first['view_cursor'] != second['view_cursor']


async def test_view_foreign_conversation_stays_404_for_background_tasks(make_client, principal, auth_headers) -> None:
    """Чужой разговор не отдаёт и список задач: единый 404 до запроса задач."""
    # Arrange
    tasks = _TaskQuery((_view(),))
    container = _view_container(principal, tasks=tasks)
    container.auth_service = SimpleNamespace(resolve=auth_service(replace(principal, user_id='u-2')))

    # Act
    async with make_client(container) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    # Assert
    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'
    assert tasks.calls == []


async def test_view_background_tasks_failure_keeps_conversation_view(make_client, principal, auth_headers) -> None:
    """Сбой чтения задач логируется и не роняет view."""

    class _BrokenQuery:
        async def execute(self, **_kwargs: object) -> tuple[SubagentTaskView, ...]:
            raise RuntimeError('db down')

    buf, _ = _capture_json_logs()

    async with make_client(_view_container(principal, tasks=_BrokenQuery())) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    assert response.status_code == 200
    assert response.json()['background_tasks'] == []
    records = [
        item for item in _parse_json_lines(buf) if item['message'] == 'api: фоновые задачи разговора не прочитаны'
    ]
    assert records
    assert records[0]['level'] == 'WARNING'
    assert records[0]['error_type'] == 'RuntimeError'


def _cancel_container(*, result: Any = None, error: Exception | None = None) -> FakeContainer:
    return FakeContainer(
        auth_service=SessionService(),
        cancel_subagent_task_use_case=CommandUseCase(result=result, error=error),
    )


async def test_cancel_background_task_uses_principal_and_container_use_case(make_client, auth_headers) -> None:
    """Отмена идёт через use case; владелец и разговор приходят серверно."""
    # Arrange
    result = CancelSubagentTaskResult(
        task=_view(status=SubagentTaskStatus.ACTIVE, cancel_requested=True), cancelling=True
    )
    container = _cancel_container(result=result)
    use_case = cast('Any', container).cancel_subagent_task_use_case

    # Act
    async with make_client(container) as client:
        response = await client.post(
            f'/conversations/{CONVERSATION}/background-tasks/task-1/cancel',
            headers=auth_headers,
        )

    # Assert
    assert response.status_code == 200
    body = response.json()
    assert body == {
        'ok': True,
        'task_id': 'task-1',
        'status': 'cancelling',
        'cancelling': True,
        'cancel_requested': True,
        'terminal': False,
    }
    assert len(use_case.calls) == 1
    command = use_case.calls[0]
    assert command.actor_user_id == OWNER
    assert command.task_id == 'task-1'
    assert command.source is SubagentCancelSource.USER
    assert command.parent_conversation_id == CONVERSATION


async def test_cancel_background_task_foreign_or_missing_is_404(make_client, auth_headers) -> None:
    """Чужая/неизвестная задача — единый 404 без раскрытия существования."""
    # Arrange
    container = _cancel_container(error=NotFoundError('Фоновая задача не найдена.'))

    # Act
    async with make_client(container) as client:
        response = await client.post(
            '/conversations/c-1/background-tasks/task-foreign/cancel',
            headers=auth_headers,
        )

    # Assert
    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'


async def test_cancel_background_task_rejects_body_fields(make_client, auth_headers) -> None:
    """Тело отмены пустое: лишние поля отклоняются до сценария."""
    # Arrange
    container = _cancel_container(result=CancelSubagentTaskResult(task=_view(), cancelling=True))

    # Act
    async with make_client(container) as client:
        response = await client.post(
            '/conversations/c-1/background-tasks/task-1/cancel',
            json={'user_id': 'u-owner'},
            headers=auth_headers,
        )

    # Assert
    assert response.status_code == 422
    assert response.json()['params']['reason'] == 'unsupported_field'
    assert cast('Any', container).cancel_subagent_task_use_case.calls == []
