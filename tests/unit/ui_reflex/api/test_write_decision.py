"""`POST /proposals/{id}/decision`: повтор, конфликт и best-effort продолжение."""

from __future__ import annotations

import logging

import pytest
from tests.unit.ui_reflex.api.write_support import (
    PROPOSAL_ID,
    RUN,
    FakeContainer,
    KeywordUseCase,
    ResumeUseCase,
    SessionService,
    SnapshotQuery,
    approval_result,
)

from src.application.approvals.dto import ProposalStatus
from src.application.errors import (
    BusyError,
    ForbiddenError,
    InvalidCommandError,
    NotFoundError,
    VersionConflictError,
)
from src.application.events import RunStatus
from src.ui_reflex.api.writes.limits import MAX_DECISION_COMMENT_CHARS


def _container(
    *,
    resolve: KeywordUseCase | None = None,
    resume: ResumeUseCase | None = None,
    snapshot: SnapshotQuery | None = None,
) -> FakeContainer:
    """Контейнер с решением HITL и продолжением запуска."""
    return FakeContainer(
        auth_service=SessionService(),
        resolve_approval_use_case=resolve or KeywordUseCase(result=approval_result()),
        resume_run_use_case=resume or ResumeUseCase(),
        get_run_snapshot_query=snapshot or SnapshotQuery(status=RunStatus.ACCEPTED),
    )


def _path(proposal_id: str = PROPOSAL_ID) -> str:
    """Путь решения по предложению."""
    return f'/proposals/{proposal_id}/decision'


async def test_decision_requeues_run_when_batch_complete(make_client, auth_headers) -> None:
    """Полный batch решён: продолжение поставлено, ответ `requeued`."""
    # Arrange
    resolve = KeywordUseCase(
        result=approval_result(resume_decisions=({'type': 'approve'},)),
    )
    resume = ResumeUseCase()

    # Act
    async with make_client(_container(resolve=resolve, resume=resume)) as client:
        response = await client.post(_path(), json={'decision': 'approve'}, headers=auth_headers)

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body['applied'] is True
    assert body['proposal_status'] == 'approved'
    assert body['status_message'].startswith('Вызов внешнего инструмента подтверждён.')
    assert body['resume'] == {'requested': True, 'status': 'requeued'}
    assert resume.calls[0].decisions == ({'type': 'approve'},)
    assert not hasattr(resume.calls[0], 'run_secrets')


async def test_decision_returns_same_result_on_repeat(make_client, auth_headers) -> None:
    """Повтор решения: 200 с сохранённым решением и тем же статусом."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result())

    # Act
    async with make_client(_container(resolve=resolve)) as client:
        first = await client.post(_path(), json={'decision': 'approve'}, headers=auth_headers)
        second = await client.post(_path(), json={'decision': 'approve'}, headers=auth_headers)

    # Assert
    assert first.status_code == second.status_code == 200
    assert second.json()['applied'] is True
    assert second.json()['decision'] == 'approve'


async def test_opposite_decision_returns_409_with_current_state(make_client, auth_headers) -> None:
    """Противоположное решение — 409 с текущим решением и статусом запуска."""
    # Arrange
    resolve = KeywordUseCase(
        result=approval_result(decision='reject', applied=False, proposal_status=ProposalStatus.REJECTED),
    )

    # Act
    async with make_client(_container(resolve=resolve)) as client:
        response = await client.post(_path(), json={'decision': 'approve'}, headers=auth_headers)

    # Assert
    body = response.json()
    assert response.status_code == 409
    assert body['code'] == 'already_resolved'
    assert body['params'] == {
        'proposal_id': PROPOSAL_ID,
        'current_decision': 'reject',
        'proposal_status': 'rejected',
        'run_status': 'accepted',
    }


async def test_decision_treats_already_requeued_as_success(make_client, auth_headers) -> None:
    """Продолжение уже поставлено — 200 и `already_requested`, не ошибка клиента."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result(resume_decisions=({'type': 'reject'},)))
    resume = ResumeUseCase(error=BusyError('Запуск не ожидает решения.'))
    snapshot = SnapshotQuery(status=RunStatus.RUNNING)

    # Act
    async with make_client(_container(resolve=resolve, resume=resume, snapshot=snapshot)) as client:
        response = await client.post(_path(), json={'decision': 'approve'}, headers=auth_headers)

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body['resume'] == {'requested': True, 'status': 'already_requested'}
    assert body['run_status'] == 'running'


async def test_decision_marks_terminal_run_as_not_needed(make_client, auth_headers) -> None:
    """Терминальный запуск продолжать нечем: `not_needed`, решение остаётся durable."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result(resume_decisions=({'type': 'approve'},)))
    resume = ResumeUseCase(error=BusyError('Запуск уже завершён.'))
    snapshot = SnapshotQuery(status=RunStatus.COMPLETED)

    # Act
    async with make_client(_container(resolve=resolve, resume=resume, snapshot=snapshot)) as client:
        response = await client.post(_path(), json={'decision': 'approve'}, headers=auth_headers)

    # Assert
    assert response.status_code == 200
    assert response.json()['resume'] == {'requested': True, 'status': 'not_needed'}
    assert response.json()['run_status'] == 'completed'


async def test_decision_busy_requeue_logs_warning(
    make_client,
    auth_headers,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Занятый requeue — ожидаемый отказ: WARNING с идентификаторами и без стектрейса."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result(resume_decisions=({'type': 'approve'},)))
    resume = ResumeUseCase(error=BusyError('Запуск уже не ждёт решения.'))
    snapshot = SnapshotQuery(status=RunStatus.RUNNING)

    # Act
    with caplog.at_level(logging.WARNING, logger='src.ui_reflex.api.writes.decisions'):
        async with make_client(_container(resolve=resolve, resume=resume, snapshot=snapshot)) as client:
            response = await client.post(_path(), json={'decision': 'approve'}, headers=auth_headers)

    # Assert
    assert response.status_code == 200
    assert response.json()['resume'] == {'requested': True, 'status': 'already_requested'}
    records = [record for record in caplog.records if record.message == 'решение: продолжение не требуется']
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert getattr(record, 'run_id', None) == RUN
    assert getattr(record, 'proposal_id', None) == PROPOSAL_ID
    assert getattr(record, 'code', None) == 'busy'
    assert getattr(record, 'resume_status', None) == 'already_requested'
    assert record.exc_info is None


async def test_decision_persists_when_requeue_fails(
    make_client,
    auth_headers,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой продолжения не отменяет решение: 200, `resume.failed`, WARNING с идентификаторами."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result(resume_decisions=({'type': 'approve'},)))
    resume = ResumeUseCase(error=RuntimeError('broker down'))

    # Act
    with caplog.at_level(logging.WARNING, logger='src.ui_reflex.api.writes.decisions'):
        async with make_client(_container(resolve=resolve, resume=resume)) as client:
            response = await client.post(_path(), json={'decision': 'approve'}, headers=auth_headers)

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body['applied'] is True
    assert body['resume'] == {'requested': True, 'status': 'failed', 'error_code': 'internal'}
    failed = [record for record in caplog.records if record.message == 'решение: продолжение не поставлено']
    assert failed
    assert getattr(failed[0], 'run_id', None) == RUN
    assert getattr(failed[0], 'proposal_id', None) == PROPOSAL_ID
    assert getattr(failed[0], 'error_type', None) == 'RuntimeError'


async def test_decision_resume_without_batch_is_not_needed(make_client, auth_headers) -> None:
    """Batch не решён: продолжение не запрашивается, run ждёт остальные карточки."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result(decision='reject', applied=False))
    resume = ResumeUseCase()

    # Act
    async with make_client(_container(resolve=resolve, resume=resume)) as client:
        response = await client.post(_path(), json={'decision': 'reject'}, headers=auth_headers)

    # Assert
    assert response.status_code == 200
    assert response.json()['resume'] == {'requested': False, 'status': 'not_needed'}
    assert resume.calls == []


async def test_decision_foreign_proposal_is_uniform_not_found(make_client, auth_headers) -> None:
    """Чужое предложение неотличимо от отсутствующего: 404 без деталей владельца."""
    # Arrange
    resolve = KeywordUseCase(error=ForbiddenError('Решение по предложению может принять только владелец предложения.'))

    # Act
    async with make_client(_container(resolve=resolve)) as client:
        response = await client.post(_path(), json={'decision': 'approve'}, headers=auth_headers)

    # Assert
    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'


@pytest.mark.parametrize(
    ('error', 'status', 'code'),
    [
        (NotFoundError('Предложение не найдено.'), 404, 'not_found'),
        (InvalidCommandError('Секция неизвестна.'), 422, 'invalid_command'),
        (VersionConflictError('Исходные данные изменились.'), 409, 'version_conflict'),
    ],
)
async def test_decision_maps_application_errors(
    make_client,
    auth_headers,
    error: Exception,
    status: int,
    code: str,
) -> None:
    """Ошибки сценария решения сохраняют свой код и статус."""
    # Arrange
    resolve = KeywordUseCase(error=error)

    # Act
    async with make_client(_container(resolve=resolve)) as client:
        response = await client.post(_path(), json={'decision': 'approve'}, headers=auth_headers)

    # Assert
    assert response.status_code == status
    assert response.json()['code'] == code


@pytest.mark.parametrize('decision', ['maybe', '', None, 1])
async def test_decision_rejects_invalid_decision(make_client, auth_headers, decision: object) -> None:
    """Решение только `approve`/`reject`; остальное — 422 с машинной причиной."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result())

    # Act
    async with make_client(_container(resolve=resolve)) as client:
        response = await client.post(_path(), json={'decision': decision}, headers=auth_headers)

    # Assert
    assert response.status_code == 422
    assert response.json()['params']['reason'] == 'invalid_decision'
    assert resolve.calls == []


async def test_decision_rejects_long_comment(make_client, auth_headers) -> None:
    """Комментарий длиннее предела — 422 до решения."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result())

    # Act
    async with make_client(_container(resolve=resolve)) as client:
        response = await client.post(
            _path(),
            json={'decision': 'approve', 'comment': 'x' * (MAX_DECISION_COMMENT_CHARS + 1)},
            headers=auth_headers,
        )

    # Assert
    assert response.status_code == 422
    assert response.json()['params'] == {'reason': 'comment_too_long', 'limit': MAX_DECISION_COMMENT_CHARS}
    assert resolve.calls == []


async def test_decision_passes_comment_and_principal(make_client, auth_headers) -> None:
    """Решение принимается от principal, комментарий доходит до сценария."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result(decision='reject', applied=False))

    # Act
    async with make_client(_container(resolve=resolve)) as client:
        response = await client.post(
            _path(),
            json={'decision': 'reject', 'comment': ' нет оснований '},
            headers=auth_headers,
        )

    # Assert
    assert response.status_code == 200
    call = resolve.calls[0]
    assert call['actor_user_id'] == 'u-owner'
    assert call['proposal_id'] == PROPOSAL_ID
    assert call['decision'] == 'reject'
    assert call['comment'] == 'нет оснований'
    assert response.json()['run_id'] == RUN


async def test_decision_plain_approve_returns_no_edit_fields(make_client, auth_headers) -> None:
    """Платформенное подтверждение не редактирует содержимое и не отдаёт поля правки."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result())

    # Act
    async with make_client(_container(resolve=resolve)) as client:
        response = await client.post(_path(), json={'decision': 'approve'}, headers=auth_headers)

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert 'edited_by_user' not in body
    assert 'edited_after_text' not in body


async def test_decision_rejects_edited_after_text_field(make_client, auth_headers) -> None:
    """Пользовательская правка не принимается: платформенные предложения не редактируются."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result())

    # Act
    async with make_client(_container(resolve=resolve)) as client:
        response = await client.post(
            _path(),
            json={'decision': 'approve', 'edited_after_text': 'Мой текст'},
            headers=auth_headers,
        )

    # Assert
    body = response.json()
    assert response.status_code == 422
    assert body['params']['reason'] == 'unsupported_field'
    assert resolve.calls == []


async def test_decision_rejects_unknown_payload_field(make_client, auth_headers) -> None:
    """Allowlist полей решения не расширяется молча."""
    # Arrange
    resolve = KeywordUseCase(result=approval_result())

    # Act
    async with make_client(_container(resolve=resolve)) as client:
        response = await client.post(
            _path(),
            json={'decision': 'approve', 'unexpected': 'x'},
            headers=auth_headers,
        )

    # Assert
    assert response.status_code == 422
    assert response.json()['params']['reason'] == 'unsupported_field'
    assert resolve.calls == []
