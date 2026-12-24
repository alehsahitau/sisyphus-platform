"""`POST /conversations/{id}/turns`: ключ идемпотентности, форма тела и маппинг ошибок."""

from __future__ import annotations

from typing import Any

import pytest
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines
from tests.unit.ui_reflex.api.write_support import (
    CONVERSATION,
    OWNER,
    RUN,
    CommandUseCase,
    FakeContainer,
    KeywordUseCase,
    SessionService,
    conversation_page,
    run_record,
)

from src.application.errors import (
    AccountDeletedError,
    BusyError,
    ForbiddenError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
    RunExecutionUnavailableError,
    TurnAcceptWriteError,
)
from src.application.events import RunStatus
from src.ui_reflex.api.limits import MAX_JSON_BODY_BYTES
from src.ui_reflex.api.writes.limits import MAX_TURN_PROMPT_CHARS

_KEY_HEADERS = 'idempotency-key'


def _container(
    *,
    accept: CommandUseCase | None = None,
    page: Any | None = None,
    auth: SessionService | None = None,
) -> FakeContainer:
    """Контейнер с приёмом хода и страницей истории."""
    return FakeContainer(
        auth_service=auth or SessionService(),
        accept_turn_use_case=accept or CommandUseCase(result=run_record()),
        get_conversation_page_query=page or KeywordUseCase(result=conversation_page()),
    )


def _path(conversation_id: str = CONVERSATION) -> str:
    """Путь приёма хода (в unit-клиенте mount `/api/v1` не применяется)."""
    return f'/conversations/{conversation_id}/turns'


async def test_turn_requires_idempotency_key(make_client, auth_headers) -> None:
    """Без `Idempotency-Key` приём не начинается: 400 с машинным кодом."""
    # Arrange
    accept = CommandUseCase(result=run_record())

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(_path(), json={'text': 'привет'}, headers=auth_headers)

    # Assert
    assert response.status_code == 400
    assert response.json()['code'] == 'missing_idempotency_key'
    assert accept.calls == []


async def test_turn_write_rejection_message_is_localized(make_client, auth_headers) -> None:
    """Отказ write-границы пишет `message` на языке запроса."""
    from src.ui_reflex.i18n import CATALOGS  # noqa: PLC0415 - нужен только этой проверке

    accept = CommandUseCase(result=run_record())

    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            params={'locale': 'en'},
            json={'text': 'привет'},
            headers=auth_headers,
        )

    body = response.json()
    assert response.status_code == 400
    assert body['code'] == 'missing_idempotency_key'
    assert body['message'] == CATALOGS['en']['errors.missing_idempotency_key']


async def test_turn_application_error_message_is_localized(make_client, auth_headers) -> None:
    """Типизированный отказ сценария в write-слое тоже следует языку запроса."""
    from src.ui_reflex.i18n import CATALOGS  # noqa: PLC0415 - нужен только этой проверке

    accept = CommandUseCase(error=NotFoundError('Разговор не найден.'))

    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            params={'locale': 'en'},
            json={'text': 'привет'},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    body = response.json()
    assert response.status_code == 404
    assert body['code'] == 'not_found'
    assert body['message'] == CATALOGS['en']['errors.not_found']


@pytest.mark.parametrize('key', ['has space', 'a' * 129, 'k/1'])
async def test_turn_rejects_invalid_idempotency_key(make_client, auth_headers, key: str) -> None:
    """Ключ вне алфавита или длины отклоняется до сценария."""
    # Arrange
    accept = CommandUseCase(result=run_record())

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет'},
            headers={**auth_headers, _KEY_HEADERS: key},
        )

    # Assert
    assert response.status_code == 400
    assert response.json()['code'] == 'invalid_idempotency_key'
    assert accept.calls == []


async def test_turn_rejects_unknown_body_fields(make_client, auth_headers) -> None:
    """Неизвестные поля тела — 422 `unsupported_field` со списком полей."""
    # Arrange
    accept = CommandUseCase(result=run_record())

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет', 'temperature': 0.2},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    body = response.json()
    assert response.status_code == 422
    assert body['code'] == 'invalid_command'
    assert body['params']['reason'] == 'unsupported_field'
    assert body['params']['fields'] == ['temperature']
    assert accept.calls == []


@pytest.mark.parametrize(
    ('text', 'reason'),
    [('   ', 'empty_text'), ('x' * (MAX_TURN_PROMPT_CHARS + 1), 'text_too_long')],
)
async def test_turn_rejects_empty_and_oversized_text(make_client, auth_headers, text: str, reason: str) -> None:
    """Пустой и гигантский текст отклоняются формой до сценария."""
    # Arrange
    accept = CommandUseCase(result=run_record())

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': text},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == 422
    assert response.json()['params']['reason'] == reason
    assert accept.calls == []


async def test_turn_uses_principal_not_body_user_id(make_client, auth_headers) -> None:
    """Владелец, thread и ключ берутся из principal/пути/заголовка, не из тела."""
    # Arrange
    accept = CommandUseCase(result=run_record())

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'Подготовь план', 'model': 'mistral:mistral-small', 'reasoning': 'high'},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == 200
    command = accept.calls[0]
    assert command.user_id == OWNER
    assert command.thread_id == CONVERSATION
    assert command.idempotency_key == 'k-1'
    assert command.modes == {'model': 'mistral:mistral-small', 'reasoning': 'high'}
    assert command.run_secrets is None


async def test_turn_response_includes_required_credentials(make_client, auth_headers) -> None:
    """Поле `required_credentials` отдаётся как есть из записи запуска."""
    # Arrange
    accept = CommandUseCase(result=run_record(required_credentials=('llm:mistral', 'mcp:srv-1')))

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет'},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    body = response.json()
    assert body['ok'] is True
    assert body['required_credentials'] == ['llm:mistral', 'mcp:srv-1']
    assert body['message_id'] == 'm-1'
    assert body['status'] == 'accepted'


async def test_turn_repeat_same_key_returns_same_run_payload(make_client, auth_headers) -> None:
    """Повтор с тем же ключом даёт тот же run: серверный replay, не новый запуск."""
    # Arrange
    accept = CommandUseCase(result=run_record())
    headers = {**auth_headers, _KEY_HEADERS: 'k-repeat'}

    # Act
    async with make_client(_container(accept=accept)) as client:
        first = await client.post(_path(), json={'text': 'привет'}, headers=headers)
        second = await client.post(_path(), json={'text': 'привет'}, headers=headers)

    # Assert
    assert first.status_code == second.status_code == 200
    assert first.json()['run_id'] == second.json()['run_id'] == RUN
    assert [call.idempotency_key for call in accept.calls] == ['k-repeat', 'k-repeat']


async def test_turn_does_not_recreate_tombstoned_conversation(make_client, auth_headers) -> None:
    """Tombstone разговора — 404 и ни одного второго вызова сценария."""
    # Arrange
    accept = CommandUseCase(error=NotFoundError('Разговор не найден.', details={'conversation_id': CONVERSATION}))

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет'},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'
    assert len(accept.calls) == 1


@pytest.mark.parametrize(
    'field_name',
    ['user_id', 'thread_id', 'run_secrets', 'secrets', 'idempotency_key'],
)
async def test_turn_never_accepts_service_fields(make_client, auth_headers, field_name: str) -> None:
    """Владелец, контекст, секреты и ключ в теле запрещены всегда."""
    # Arrange
    accept = CommandUseCase(result=run_record())

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет', field_name: 'значение'},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == 422
    assert response.json()['params']['fields'] == [field_name]
    assert accept.calls == []


@pytest.mark.parametrize(
    ('error', 'status'),
    [
        (InvalidCommandError('Отклонено.', details={'reason': 'run_closed'}), 422),
        (BusyError('Занято.'), 409),
        (IdempotencyConflictError('Другой fingerprint.'), 409),
        (NotFoundError('Не найдено.'), 404),
        (AccountDeletedError('Аккаунт удалён.'), 410),
        (RunExecutionUnavailableError('Режим не поддерживает worker.'), 503),
        (TurnAcceptWriteError('Транзакция откатилась.'), 503),
    ],
)
async def test_turn_maps_application_error_to_http_code(
    make_client,
    auth_headers,
    error: Exception,
    status: int,
) -> None:
    """Типизированные ошибки сценария отображаются в свои HTTP-статусы."""
    # Arrange
    accept = CommandUseCase(error=error)

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет'},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == status
    assert response.headers['cache-control'] == 'no-store'


async def test_turn_foreign_conversation_is_uniform_not_found(make_client, auth_headers) -> None:
    """Чужой разговор неотличим от отсутствующего: единый 404, существование не раскрыто."""
    # Arrange
    accept = CommandUseCase(error=ForbiddenError('Разговор принадлежит другому пользователю.'))

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет'},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'
    assert 'Принадлежит' not in response.text


async def test_turn_maps_payload_too_large_to_413(make_client, auth_headers) -> None:
    """Тело больше `MAX_JSON_BODY_BYTES` режет middleware до обработчика."""
    # Arrange
    accept = CommandUseCase(result=run_record())
    oversized = 'x' * (MAX_JSON_BODY_BYTES + 1)

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': oversized},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == 413
    assert response.json()['code'] == 'payload_too_large'
    assert accept.calls == []


async def test_turn_message_lookup_failure_keeps_acceptance(make_client, auth_headers) -> None:
    """Сбой чтения истории не отменяет приём: `message_id=null` и WARNING."""
    # Arrange
    buf, _ = _capture_json_logs()
    page = CommandUseCase(error=RuntimeError('history unavailable'))

    # Act
    async with make_client(_container(page=page)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет'},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == 200
    assert response.json()['message_id'] is None
    events = [item for item in _parse_json_lines(buf) if item['message'] == 'api: сообщение хода не прочитано']
    assert events
    assert events[0]['level'] == 'WARNING'
    assert events[0]['run_id'] == RUN


async def test_turn_rejection_is_logged_warning_with_code(make_client, auth_headers) -> None:
    """Отказ write-запроса пишется WARNING с `code` и идентификаторами."""
    # Arrange
    buf, _ = _capture_json_logs()
    container = _container()

    # Act
    async with make_client(container) as client:
        await client.post(_path(), json={'text': 'привет'}, headers=auth_headers)

    # Assert
    records = [
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'api: запрос отклонён' and item.get('code') == 'missing_idempotency_key'
    ]
    assert records
    assert records[0]['level'] == 'WARNING'
    assert records[0]['user_id'] == OWNER
    assert records[0]['conversation_id'] == CONVERSATION


async def test_turn_unexpected_failure_is_internal_without_details(make_client, auth_headers) -> None:
    """Непредвиденный сбой — 500 `internal` без traceback и деталей в теле."""
    # Arrange
    accept = CommandUseCase(error=RuntimeError('secret detail'))

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет'},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == 500
    assert response.json()['code'] == 'internal'
    assert 'secret detail' not in response.text


async def test_turn_reasoning_must_be_known_value(make_client, auth_headers) -> None:
    """Неизвестный уровень reasoning — отказ формы, а не выбор сервера по умолчанию."""
    # Arrange
    accept = CommandUseCase(result=run_record())

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет', 'reasoning': 'maximum'},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == 422
    assert response.json()['params'] == {'reason': 'invalid_field', 'field': 'reasoning'}
    assert accept.calls == []


async def test_turn_replay_after_worker_claim_returns_current_status(make_client, auth_headers) -> None:
    """Повтор может вернуть уже захваченный запуск: статус берётся из записи, не константа."""
    # Arrange
    accept = CommandUseCase(result=run_record(status=RunStatus.RUNNING))

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет'},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == 200
    assert response.json()['status'] == 'running'


@pytest.mark.parametrize('level', ['medium', 'minimal', 'none', 'xhigh', 'max'])
async def test_turn_accepts_extended_reasoning_levels(make_client, auth_headers, level: str) -> None:
    """API хода принимает общие уровни reasoning, включая medium и max."""
    # Arrange
    accept = CommandUseCase(result=run_record())

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _path(),
            json={'text': 'привет', 'reasoning': level},
            headers={**auth_headers, _KEY_HEADERS: 'k-1'},
        )

    # Assert
    assert response.status_code == 200
    assert accept.calls[0].modes == {'reasoning': level}
