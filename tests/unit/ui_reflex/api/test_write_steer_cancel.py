# mypy: disable-error-code="no-untyped-def,arg-type"
"""`POST /runs/{id}/steer` и `/cancel`: гонки статуса и фактический исход отмены."""

from __future__ import annotations

import pytest
from tests.unit.ui_reflex.api.write_support import (
    NOW,
    RUN,
    CommandUseCase,
    FakeContainer,
    SessionService,
    SnapshotQuery,
    run_record,
)

from src.application.errors import ForbiddenError, InvalidCommandError, NotFoundError
from src.application.events import RunStatus
from src.application.runs.queue import RequestSteerCommand


def _container(
    *,
    steer: CommandUseCase | None = None,
    cancel: CommandUseCase | None = None,
    snapshot: SnapshotQuery | None = None,
) -> FakeContainer:
    """Контейнер с управлением запуском."""
    return FakeContainer(
        auth_service=SessionService(),
        request_steer_use_case=steer or CommandUseCase(result=True),
        cancel_run_use_case=cancel or CommandUseCase(result=run_record(status=RunStatus.CANCELLED)),
        get_run_snapshot_query=snapshot or SnapshotQuery(status=RunStatus.RUNNING),
    )


@pytest.mark.parametrize('reason', ['not_running', 'queue_empty'])
async def test_steer_rejects_unavailable_request(make_client, auth_headers, reason: str) -> None:
    """Steer возможен только у `running` с непустой очередью — иначе 422 с причиной."""
    # Arrange
    steer = CommandUseCase(error=InvalidCommandError('нельзя', details={'reason': reason}))

    # Act
    async with make_client(_container(steer=steer)) as client:
        response = await client.post(f'/runs/{RUN}/steer', headers=auth_headers)

    # Assert
    assert response.status_code == 422
    assert response.json()['code'] == 'invalid_command'
    assert response.json()['params']['reason'] == reason


async def test_steer_acks_without_status(make_client, auth_headers) -> None:
    """Успех не дублирует статус: он мог измениться сразу после проверки."""
    # Arrange
    steer = CommandUseCase(result=True)

    # Act
    async with make_client(_container(steer=steer)) as client:
        response = await client.post(f'/runs/{RUN}/steer', headers=auth_headers)

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body == {'ok': True, 'run_id': RUN, 'steer_requested': True}
    assert steer.calls == [RequestSteerCommand(user_id='u-owner', run_id=RUN)]


async def test_steer_returns_409_when_flag_not_set(make_client, auth_headers) -> None:
    """Гонка: флаг не выставлен — 409 `busy` с фактическим статусом запуска."""
    # Arrange
    container = _container(steer=CommandUseCase(result=False), snapshot=SnapshotQuery(status=RunStatus.COMPLETED))

    # Act
    async with make_client(container) as client:
        response = await client.post(f'/runs/{RUN}/steer', headers=auth_headers)

    # Assert
    body = response.json()
    assert response.status_code == 409
    assert body['code'] == 'busy'
    assert body['params'] == {'run_id': RUN, 'run_status': 'completed'}


async def test_steer_rejects_body_fields(make_client, auth_headers) -> None:
    """Тело steer не несёт данных: лишнее поле — отказ формы."""
    # Arrange
    steer = CommandUseCase(result=True)

    # Act
    async with make_client(_container(steer=steer)) as client:
        response = await client.post(f'/runs/{RUN}/steer', json={'run_id': RUN}, headers=auth_headers)

    # Assert
    assert response.status_code == 422
    assert response.json()['params']['reason'] == 'unsupported_field'
    assert steer.calls == []


async def test_steer_foreign_run_is_uniform_not_found(make_client, auth_headers) -> None:
    """Чужой запуск: единый 404, существование не раскрыто."""
    # Arrange
    steer = CommandUseCase(error=ForbiddenError('Управлять доставкой может только владелец запуска.'))

    # Act
    async with make_client(_container(steer=steer)) as client:
        response = await client.post(f'/runs/{RUN}/steer', headers=auth_headers)

    # Assert
    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'


async def test_cancel_returns_actual_status_when_already_completed(make_client, auth_headers) -> None:
    """Cancel против завершения не перекрашивает `completed` в `cancelled`."""
    # Arrange
    cancel = CommandUseCase(result=run_record(status=RunStatus.COMPLETED))

    # Act
    async with make_client(_container(cancel=cancel)) as client:
        response = await client.post(f'/runs/{RUN}/cancel', headers=auth_headers)

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body['status'] == 'completed'
    assert body['cancelled'] is False
    assert body['terminal'] is True
    assert body['cancel_requested_at'] is None


async def test_cancel_returns_cancel_requested_for_running(make_client, auth_headers) -> None:
    """У `running` отмена кооперативна: статус остаётся, флаг заполнен."""
    # Arrange
    cancel = CommandUseCase(result=run_record(status=RunStatus.RUNNING, cancel_requested_at=NOW))

    # Act
    async with make_client(_container(cancel=cancel)) as client:
        response = await client.post(f'/runs/{RUN}/cancel', headers=auth_headers)

    # Assert
    body = response.json()
    assert body['status'] == 'running'
    assert body['cancelled'] is False
    assert body['terminal'] is False
    assert body['cancel_requested_at'] == NOW.isoformat()


async def test_cancel_is_idempotent(make_client, auth_headers) -> None:
    """Повтор отмены возвращает тот же результат без второй мутации."""
    # Arrange
    cancel = CommandUseCase(result=run_record(status=RunStatus.CANCELLED))

    # Act
    async with make_client(_container(cancel=cancel)) as client:
        first = await client.post(f'/runs/{RUN}/cancel', headers=auth_headers)
        second = await client.post(f'/runs/{RUN}/cancel', headers=auth_headers)

    # Assert
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()['cancelled'] is True
    assert first.json()['terminal'] is True
    assert len(cancel.calls) == 2


async def test_cancel_unknown_run_is_404(make_client, auth_headers) -> None:
    """Неизвестный запуск — 404 `not_found`."""
    # Arrange
    cancel = CommandUseCase(error=NotFoundError('Запуск не найден.', details={'run_id': RUN}))

    # Act
    async with make_client(_container(cancel=cancel)) as client:
        response = await client.post(f'/runs/{RUN}/cancel', headers=auth_headers)

    # Assert
    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'
