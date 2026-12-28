"""HTTP-граница голосового ввода: сессия, CSRF, пределы записи."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.errors import SpeechRejectedError, SpeechUnavailableError
from src.application.speech.service import SpeechTranscriptionService, TranscriptionAdmissionGate
from src.infrastructure.logging import clear_log_context
from src.ui_reflex.auth import routes as auth_routes
from src.ui_reflex.auth.routes import CSRF_HEADER, SESSION_COOKIE, auth_app
from src.ui_reflex.i18n import CATALOGS

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Sequence

    from starlette.types import Message, Scope

_TOKEN = 'sid-token-' + 'x' * 32

_HEADERS = {
    'origin': 'https://app.example',
    CSRF_HEADER: '1',
    'content-type': 'audio/webm',
}


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Разрешить тестовый origin в CSRF-проверке."""
    monkeypatch.setattr('src.ui_reflex.runtime.framework_config._EFFECTIVE_ORIGINS', ('https://app.example',))


@pytest.fixture(autouse=True)
def _fresh_transcription_gate() -> None:
    """Слоты распознавания живут на приложении: изолируем тесты друг от друга."""
    auth_app.state.transcription_gate = TranscriptionAdmissionGate()


class _ScriptedTranscriber:
    """Транскрайбер-двойник: делегирует вызов переданной функции."""

    def __init__(self, transcribe: Callable[..., str]) -> None:
        self._transcribe = transcribe

    def transcribe(self, audio: bytes, *, content_type: str) -> str:
        return self._transcribe(audio, content_type=content_type)


def _container(*, transcribe: Any, resolve: Any = None, max_audio_bytes: int = 1024) -> Any:
    """Fake-контейнер: сессия и реальный сервис со слотом без PostgreSQL и модели."""

    async def _resolve(token: str) -> Any:
        del token
        return SimpleNamespace(user_id='user-1', locale='ru')

    async def _no_session(token: str) -> None:
        del token

    return SimpleNamespace(
        auth_service=SimpleNamespace(resolve=resolve or _resolve),
        transcription_service=SpeechTranscriptionService(
            transcriber=_ScriptedTranscriber(transcribe),
            max_audio_bytes=max_audio_bytes,
        ),
    )


@asynccontextmanager
async def _client() -> AsyncGenerator[AsyncClient]:
    """HTTP-клиент поверх ASGI-приложения роутов."""
    transport = ASGITransport(app=auth_app)
    async with AsyncClient(transport=transport, base_url='https://app.example') as client:
        yield client


def _cookie() -> dict[str, str]:
    return {'cookie': f'{SESSION_COOKIE}={_TOKEN}'}


async def test_transcribe_requires_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без действующей cookie запись не принимается и модель не грузится."""

    def _deny(*_: Any, **__: Any) -> str:
        raise AssertionError('транскрайбер без сессии не вызывается')

    monkeypatch.setattr(
        auth_routes,
        'get_app_container',
        lambda: _container(transcribe=_deny, resolve=lambda token: asyncio.sleep(0, result=None)),
    )

    async with _client() as client:
        response = await client.post('/api/transcribe', content=b'audio', headers={**_HEADERS})

    assert response.status_code == 401
    assert response.json()['code'] == 'unauthenticated'


async def test_transcribe_requires_csrf_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """Кастомный заголовок обязателен: иначе запись принималась бы с чужой страницы."""
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(transcribe=lambda **_: 'текст'))

    async with _client() as client:
        response = await client.post(
            '/api/transcribe', content=b'audio', headers={**_HEADERS, **_cookie(), CSRF_HEADER: ''}
        )

    assert response.status_code == 403


async def test_transcribe_returns_text_and_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    """Успешное распознавание отдаёт текст и запрещает кэширование ответа."""
    calls: list[tuple[bytes, str]] = []

    def _transcribe(audio: bytes, *, content_type: str) -> str:
        calls.append((audio, content_type))
        return 'привет'

    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(transcribe=_transcribe))

    async with _client() as client:
        response = await client.post('/api/transcribe', content=b'audio', headers={**_HEADERS, **_cookie()})

    assert response.status_code == 200
    assert response.json() == {'ok': True, 'text': 'привет'}
    assert response.headers['cache-control'] == 'no-store'
    assert calls
    assert calls[0][0] == b'audio'


async def test_transcribe_rejects_oversized_body_before_inference(monkeypatch: pytest.MonkeyPatch) -> None:
    """Предел размера проверяется по заголовку длины до работы модели."""

    def _deny(*_: Any, **__: Any) -> str:
        raise AssertionError('слишком большая запись не доходит до модели')

    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(transcribe=_deny))

    async with _client() as client:
        response = await client.post(
            '/api/transcribe?locale=en',
            content=b'x' * 2048,
            headers={**_HEADERS, **_cookie()},
        )

    assert response.status_code == 413
    assert response.json() == {
        'ok': False,
        'code': 'too_large',
        'message': CATALOGS['en']['errors.too_large'],
    }
    assert response.headers['content-type'] == 'application/json'
    assert int(response.headers['content-length']) == len(response.content)
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['connection'] == 'close'


def _speech_rejection(code: str, message: str, status: int) -> SpeechRejectedError:
    """Собрать отказ с индивидуальным `http_status` — контракт IO-блока."""
    error = SpeechRejectedError(code, message)
    error.http_status = status  # ty: ignore[invalid-attribute-access] - контракт IO-блока до его интеграции
    return error


@pytest.mark.parametrize(
    ('error', 'status', 'code'),
    [
        (_speech_rejection('unsupported_audio', 'Формат записи не поддерживается.', 415), 415, 'unsupported_audio'),
        (_speech_rejection('too_long', 'Запись слишком длинная.', 413), 413, 'too_long'),
        (_speech_rejection('empty_audio', 'Запись пустая.', 422), 422, 'empty_audio'),
        (_speech_rejection('empty_transcript', 'В записи не распознано речи.', 422), 422, 'empty_transcript'),
    ],
)
async def test_transcribe_maps_rejections_to_http(
    monkeypatch: pytest.MonkeyPatch, error: SpeechRejectedError, status: int, code: str
) -> None:
    """Отказы записи берут HTTP-статус из контракта исключения, а не из локальной карты."""

    def _transcribe(*_: Any, **__: Any) -> str:
        raise error

    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(transcribe=_transcribe))

    async with _client() as client:
        response = await client.post('/api/transcribe', content=b'audio', headers={**_HEADERS, **_cookie()})

    assert response.status_code == status
    assert response.json()['code'] == code


async def test_transcribe_uses_instance_status_even_for_known_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """Маршрут не переопределяет статус по коду: источник — `exc.http_status`."""
    error = _speech_rejection('too_long', 'Запись слишком длинная.', 418)

    def _transcribe(*_: Any, **__: Any) -> str:
        raise error

    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(transcribe=_transcribe))

    async with _client() as client:
        response = await client.post('/api/transcribe', content=b'audio', headers={**_HEADERS, **_cookie()})

    assert response.status_code == 418
    assert response.json()['code'] == 'too_long'


async def _post_transcribe_raw(
    *,
    chunks: Sequence[bytes],
    declared_length: int | None = None,
    receive_calls: list[int] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    """Выполнить POST `/api/transcribe` напрямую в ASGI с управляемым потоком."""
    raw_headers: list[tuple[bytes, bytes]] = [
        (b'origin', b'https://app.example'),
        (CSRF_HEADER.encode(), b'1'),
        (b'cookie', f'{SESSION_COOKIE}={_TOKEN}'.encode()),
        (b'content-type', b'audio/webm'),
    ]
    if declared_length is not None:
        raw_headers.append((b'content-length', str(declared_length).encode()))
    scope: Scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'http_version': '1.1',
        'method': 'POST',
        'scheme': 'https',
        'path': '/api/transcribe',
        'raw_path': b'/api/transcribe',
        'query_string': b'locale=en',
        'root_path': '',
        'headers': raw_headers,
        'client': ('127.0.0.1', 12345),
        'server': ('app.example', 443),
    }
    pending = list(chunks)

    async def _receive() -> Message:
        if receive_calls is not None:
            receive_calls.append(1)
        if not pending:
            return {'type': 'http.disconnect'}
        chunk = pending.pop(0)
        return {'type': 'http.request', 'body': chunk, 'more_body': bool(pending)}

    sent: list[Message] = []

    async def _send(message: Message) -> None:
        sent.append(message)

    await auth_app(scope, _receive, _send)
    start = next(message for message in sent if message['type'] == 'http.response.start')
    body = b''.join(message.get('body', b'') for message in sent if message['type'] == 'http.response.body')
    headers = {name.decode('latin-1').lower(): value.decode('latin-1') for name, value in start.get('headers', [])}
    return int(start['status']), headers, json.loads(body)


async def _post_transcribe_asgi(
    *,
    chunks: Sequence[bytes],
    declared_length: int | None,
    monkeypatch: pytest.MonkeyPatch,
    transcriber_calls: list[str],
) -> tuple[int, dict[str, str], dict[str, Any]]:
    """Выполнить POST `/api/transcribe` с подменённым контейнером."""

    def _transcribe(*_: Any, **__: Any) -> str:
        transcriber_calls.append('called')
        return 'текст'

    monkeypatch.setattr(
        auth_routes, 'get_app_container', lambda: _container(transcribe=_transcribe, max_audio_bytes=16)
    )
    return await _post_transcribe_raw(chunks=chunks, declared_length=declared_length)


@pytest.mark.parametrize(
    ('chunks', 'declared_length'),
    [
        ([b'x' * 10, b'y' * 10], None),
        ([b'x' * 10, b'y' * 10], 5),
    ],
    ids=['chunked', 'fake_content_length'],
)
async def test_transcribe_stream_limit_returns_413_without_inference(
    monkeypatch: pytest.MonkeyPatch,
    chunks: list[bytes],
    declared_length: int | None,
) -> None:
    """Chunked и заниженный `Content-Length` ограничены общим потоковым helper'ом."""
    transcriber_calls: list[str] = []

    status, headers, payload = await _post_transcribe_asgi(
        chunks=chunks,
        declared_length=declared_length,
        monkeypatch=monkeypatch,
        transcriber_calls=transcriber_calls,
    )

    assert status == 413
    assert payload == {
        'ok': False,
        'code': 'too_large',
        'message': CATALOGS['en']['errors.too_large'],
    }
    assert headers['content-type'] == 'application/json'
    assert headers['cache-control'] == 'no-store'
    assert headers['connection'] == 'close'
    assert int(headers['content-length']) > 0
    assert transcriber_calls == []


async def test_transcribe_reports_unavailable_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Недоступная модель — честный 503, а не пустой текст."""

    def _transcribe(*_: Any, **__: Any) -> str:
        raise SpeechUnavailableError('Модель распознавания речи недоступна.')

    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(transcribe=_transcribe))

    async with _client() as client:
        response = await client.post('/api/transcribe', content=b'audio', headers={**_HEADERS, **_cookie()})

    assert response.status_code == 503
    assert response.json()['code'] == 'speech_unavailable'


async def test_transcribe_resolve_error_returns_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой проверки сессии в БД — 503 auth_unavailable с логом, а не 500."""

    async def _resolve(_token: str) -> Any:
        raise RuntimeError('database unavailable')

    def _deny(*_: Any, **__: Any) -> str:
        raise AssertionError('транскрайбер не должен вызываться без проверенной сессии')

    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(transcribe=_deny, resolve=_resolve))

    async with _client() as client:
        response = await client.post('/api/transcribe', content=b'audio', headers={**_HEADERS, **_cookie()})

    assert response.status_code == 503
    assert response.json()['code'] == 'auth_unavailable'


async def test_transcribe_unexpected_error_returns_503_with_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """Неожиданный сбой распознавания логируется и даёт 503, а не 500."""
    clear_log_context()
    buf, _ = _capture_json_logs()

    def _transcribe(*_: Any, **__: Any) -> str:
        raise RuntimeError('model crashed')

    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(transcribe=_transcribe))

    async with _client() as client:
        response = await client.post('/api/transcribe', content=b'audio', headers={**_HEADERS, **_cookie()})

    assert response.status_code == 503
    assert response.json()['code'] == 'speech_unavailable'
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'речь: распознавание не выполнено']
    assert len(records) == 1
    assert records[0]['level'] == 'ERROR'
    assert records[0]['error_type'] == 'RuntimeError'


async def test_transcribe_rejects_second_concurrent_request_before_reading_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Занятый слот даёт быстрый 429 с Retry-After; второе тело не читается."""
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    class _BlockingTranscriber:
        def transcribe(self, audio: bytes, *, content_type: str) -> str:
            del audio
            calls.append(content_type)
            started.set()
            assert release.wait(timeout=5)
            return 'готово'

    service = SpeechTranscriptionService(transcriber=_BlockingTranscriber(), max_audio_bytes=1024)
    gate = auth_app.state.transcription_gate
    assert isinstance(gate, TranscriptionAdmissionGate)

    async def _resolve(_token: str) -> Any:
        return SimpleNamespace(user_id='user-1', locale='ru')

    container = SimpleNamespace(
        auth_service=SimpleNamespace(resolve=_resolve),
        transcription_service=service,
    )
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: container)

    # Arrange: первый запрос уже читает тело и держит слот в инференсе.
    first_task = asyncio.create_task(_post_transcribe_raw(chunks=[b'audio'], declared_length=5))
    assert await asyncio.to_thread(started.wait, 2), 'первый запрос не дошёл до распознавания'

    # Act: два запроса приходят, пока слот занят.
    rejected_receives: list[list[int]] = [[], []]
    rejected = await asyncio.gather(
        _post_transcribe_raw(chunks=[b'x' * 16], declared_length=16, receive_calls=rejected_receives[0]),
        _post_transcribe_raw(chunks=[b'y' * 16], declared_length=16, receive_calls=rejected_receives[1]),
    )

    # Assert: отказ до чтения тела, слот не освобождён отклонёнными запросами.
    for status, headers, payload in rejected:
        assert status == 429
        assert payload == {
            'ok': False,
            'code': 'too_many_attempts',
            'message': CATALOGS['en']['errors.too_many_attempts'],
            'retry_after_seconds': gate.busy_retry_after_seconds,
        }
        assert headers['retry-after'] == str(gate.busy_retry_after_seconds)
        assert headers['cache-control'] == 'no-store'
        assert headers['connection'] == 'close'
    assert rejected_receives == [[], []]
    assert calls == ['audio/webm']
    assert gate.active == 1

    # Assert: после освобождения слота первый и следующий запросы проходят.
    release.set()
    first_status, _, first_payload = await asyncio.wait_for(first_task, timeout=5)
    assert first_status == 200
    assert first_payload == {'ok': True, 'text': 'готово'}
    assert gate.active == 0

    next_status, _, next_payload = await _post_transcribe_raw(chunks=[b'audio'], declared_length=5)
    assert next_status == 200
    assert next_payload == {'ok': True, 'text': 'готово'}
    assert calls == ['audio/webm', 'audio/webm']


async def test_transcribe_releases_slot_after_rejected_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ по размеру освобождает слот: следующий обычный запрос проходит."""

    def _transcribe(audio: bytes, *, content_type: str) -> str:
        del audio, content_type
        return 'текст'

    service = SpeechTranscriptionService(transcriber=_ScriptedTranscriber(_transcribe), max_audio_bytes=16)

    async def _resolve(_token: str) -> Any:
        return SimpleNamespace(user_id='user-1', locale='ru')

    container = SimpleNamespace(
        auth_service=SimpleNamespace(resolve=_resolve),
        transcription_service=service,
    )
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: container)

    rejected, _, rejected_payload = await _post_transcribe_raw(chunks=[b'x' * 32], declared_length=32)
    accepted, _, accepted_payload = await _post_transcribe_raw(chunks=[b'audio'], declared_length=5)

    assert rejected == 413
    assert rejected_payload['code'] == 'too_large'
    assert accepted == 200
    assert accepted_payload == {'ok': True, 'text': 'текст'}
    gate = auth_app.state.transcription_gate
    assert isinstance(gate, TranscriptionAdmissionGate)
    assert gate.active == 0
