"""`POST /runs/{id}/messages`: очередь, повтор ключа и стабильные причины отказа."""

from __future__ import annotations

import pytest
from tests.unit.ui_reflex.api.write_support import (
    NOW,
    OWNER,
    RUN,
    CommandUseCase,
    FakeContainer,
    SessionService,
)

from src.application.errors import ForbiddenError, InvalidCommandError, NotFoundError
from src.application.runs.dto import QueuedRunMessage
from src.application.runs.queue import EnqueueRunMessageCommand
from src.application.runs.steer_triage import SteerBranchProposalView, SteerMessageResult
from src.ui_reflex.api.writes.limits import MAX_QUEUE_MESSAGE_CHARS

_KEY = 'idempotency-key'


def _queued(*, message_id: str = 'm-q1') -> QueuedRunMessage:
    """Сообщение, принятое в очередь."""
    return QueuedRunMessage(
        message_id=message_id,
        run_id=RUN,
        conversation_id='c-1',
        user_id=OWNER,
        content='уточнение',
        created_at=NOW,
    )


def _queued_result(*, message_id: str = 'm-q1') -> SteerMessageResult:
    """Результат триажа: сообщение ушло в прежнюю очередь."""
    return SteerMessageResult(kind='queued', queued=_queued(message_id=message_id))


def _side_branch_result() -> SteerMessageResult:
    """Результат триажа: предложение отдельной ветки без автозапуска."""
    return SteerMessageResult(
        kind='side_branch_proposed',
        proposal=SteerBranchProposalView(proposal_id='p-steer', preview='Отдельная тема', created_at=NOW),
    )


def _container(*, enqueue: CommandUseCase | None = None, auth: SessionService | None = None) -> FakeContainer:
    """Контейнер с триажем сообщения активного запуска."""
    return FakeContainer(
        auth_service=auth or SessionService(),
        triage_run_message_use_case=enqueue or CommandUseCase(result=_queued_result()),
    )


def _path(run_id: str = RUN) -> str:
    """Путь постановки сообщения в очередь."""
    return f'/runs/{run_id}/messages'


async def test_enqueue_requires_idempotency_key(make_client, auth_headers) -> None:
    """Без ключа очередь не меняется: 400 `missing_idempotency_key`."""
    # Arrange
    enqueue = CommandUseCase(result=_queued_result())

    # Act
    async with make_client(_container(enqueue=enqueue)) as client:
        response = await client.post(_path(), json={'text': 'ещё'}, headers=auth_headers)

    # Assert
    assert response.status_code == 400
    assert response.json()['code'] == 'missing_idempotency_key'
    assert enqueue.calls == []


@pytest.mark.parametrize(
    ('text', 'reason'),
    [(' ', 'empty_text'), ('x' * (MAX_QUEUE_MESSAGE_CHARS + 1), 'text_too_long')],
)
async def test_enqueue_rejects_empty_and_long_text(make_client, auth_headers, text: str, reason: str) -> None:
    """Пустой и длинный текст отклоняются формой; предел совпадает с прикладным."""
    # Arrange
    enqueue = CommandUseCase(result=_queued_result())

    # Act
    async with make_client(_container(enqueue=enqueue)) as client:
        response = await client.post(
            _path(),
            json={'text': text},
            headers={**auth_headers, _KEY: 'k-1'},
        )

    # Assert
    assert response.status_code == 422
    assert response.json()['params']['reason'] == reason
    assert enqueue.calls == []


async def test_enqueue_returns_message_id_and_omits_user_id(make_client, auth_headers) -> None:
    """Ответ содержит id сообщения и разговора, но не владельца."""
    # Arrange
    enqueue = CommandUseCase(result=_queued_result())

    # Act
    async with make_client(_container(enqueue=enqueue)) as client:
        response = await client.post(
            _path(),
            json={'text': 'уточнение'},
            headers={**auth_headers, _KEY: 'k-1'},
        )

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body['message_id'] == 'm-q1'
    assert body['conversation_id'] == 'c-1'
    assert body['status'] == 'queued'
    assert body['kind'] == 'queued'
    assert body['created_at'] == NOW.isoformat()
    assert 'user_id' not in body
    assert enqueue.calls[0] == EnqueueRunMessageCommand(
        user_id=OWNER,
        run_id=RUN,
        content='уточнение',
        idempotency_key='k-1',
    )


@pytest.mark.parametrize(
    ('error', 'reason', 'status'),
    [
        (InvalidCommandError('закрыт', details={'reason': 'run_closed', 'status': 'completed'}), 'run_closed', 422),
        (InvalidCommandError('полна', details={'reason': 'queue_full', 'limit': 3}), 'queue_full', 422),
        (
            InvalidCommandError('redacted', details={'reason': 'message_redacted'}),
            'message_redacted',
            422,
        ),
    ],
)
async def test_enqueue_maps_rejection_reason(
    make_client,
    auth_headers,
    error: Exception,
    reason: str,
    status: int,
) -> None:
    """Причины отказа приходят стабильным `params.reason` из сценария."""
    # Arrange
    enqueue = CommandUseCase(error=error)

    # Act
    async with make_client(_container(enqueue=enqueue)) as client:
        response = await client.post(
            _path(),
            json={'text': 'ещё'},
            headers={**auth_headers, _KEY: 'k-1'},
        )

    # Assert
    assert response.status_code == status
    assert response.json()['code'] == 'invalid_command'
    assert response.json()['params']['reason'] == reason


async def test_enqueue_foreign_run_is_uniform_not_found(make_client, auth_headers) -> None:
    """Чужой запуск неотличим от отсутствующего: 404 без деталей владельца."""
    # Arrange
    enqueue = CommandUseCase(error=ForbiddenError('Писать в запуск может только его владелец.'))

    # Act
    async with make_client(_container(enqueue=enqueue)) as client:
        response = await client.post(
            _path(),
            json={'text': 'ещё'},
            headers={**auth_headers, _KEY: 'k-1'},
        )

    # Assert
    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'


async def test_enqueue_unknown_run_is_404(make_client, auth_headers) -> None:
    """Неизвестный запуск — 404 `not_found`."""
    # Arrange
    enqueue = CommandUseCase(error=NotFoundError('Запуск не найден.', details={'run_id': RUN}))

    # Act
    async with make_client(_container(enqueue=enqueue)) as client:
        response = await client.post(
            _path(),
            json={'text': 'ещё'},
            headers={**auth_headers, _KEY: 'k-1'},
        )

    # Assert
    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'


async def test_enqueue_repeat_returns_same_message(make_client, auth_headers) -> None:
    """Повтор ключа возвращает то же сообщение и передаёт ключ в сценарий."""
    # Arrange
    enqueue = CommandUseCase(result=_queued_result(message_id='m-only'))
    headers = {**auth_headers, _KEY: 'k-repeat'}

    # Act
    async with make_client(_container(enqueue=enqueue)) as client:
        first = await client.post(_path(), json={'text': 'ещё'}, headers=headers)
        second = await client.post(_path(), json={'text': 'ещё'}, headers=headers)

    # Assert
    assert first.json()['message_id'] == second.json()['message_id'] == 'm-only'
    assert [call.idempotency_key for call in enqueue.calls] == ['k-repeat', 'k-repeat']


async def test_enqueue_side_branch_proposal_returns_202_without_message(make_client, auth_headers) -> None:
    """Предложение отдельной ветки: 202 с безопасным preview и без message_id."""
    # Arrange
    triage = CommandUseCase(result=_side_branch_result())

    # Act
    async with make_client(_container(enqueue=triage)) as client:
        response = await client.post(
            _path(),
            json={'text': 'Отдельная тема'},
            headers={**auth_headers, _KEY: 'k-branch'},
        )

    # Assert
    body = response.json()
    assert response.status_code == 202
    assert body['ok'] is True
    assert body['kind'] == 'side_branch_proposed'
    assert body['proposal'] == {
        'proposal_id': 'p-steer',
        'preview': 'Отдельная тема',
        'created_at': NOW.isoformat(),
    }
    assert 'message_id' not in body
    assert triage.calls == [
        EnqueueRunMessageCommand(
            user_id=OWNER,
            run_id=RUN,
            content='Отдельная тема',
            idempotency_key='k-branch',
        )
    ]


async def test_enqueue_uses_principal_not_body(make_client, auth_headers) -> None:
    """Владелец сообщения — principal; тело не может его подменить."""
    # Arrange
    enqueue = CommandUseCase(result=_queued_result())

    # Act
    async with make_client(_container(enqueue=enqueue)) as client:
        response = await client.post(
            _path(),
            json={'text': 'ещё', 'user_id': 'u-other'},
            headers={**auth_headers, _KEY: 'k-1'},
        )

    # Assert
    assert response.status_code == 422
    assert response.json()['params']['reason'] == 'unsupported_field'
    assert enqueue.calls == []
