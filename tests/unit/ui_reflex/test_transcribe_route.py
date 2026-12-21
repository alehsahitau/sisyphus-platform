"""HTTP-граница голосового ввода: сессия, CSRF, пределы записи."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.errors import SpeechRejectedError, SpeechUnavailableError
from src.infrastructure.logging import clear_log_context
from src.ui_reflex.auth import routes as auth_routes
from src.ui_reflex.auth.routes import CSRF_HEADER, SESSION_COOKIE, auth_app

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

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


def _container(*, transcribe: Any, resolve: Any = None) -> Any:
    """Fake-контейнер: сессия и транскрайбер без PostgreSQL и модели."""

    async def _resolve(token: str) -> Any:
        del token
        return SimpleNamespace(user_id='user-1')

    async def _no_session(token: str) -> None:
        del token

    return SimpleNamespace(
        auth_service=SimpleNamespace(resolve=resolve or _resolve),
        transcription_service=SimpleNamespace(
            transcribe=transcribe,
            max_audio_bytes=1024,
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
        response = await client.post('/api/transcribe', content=b'x' * 2048, headers={**_HEADERS, **_cookie()})

    assert response.status_code == 413
    assert response.json()['code'] == 'too_large'


@pytest.mark.parametrize(
    ('error', 'status', 'code'),
    [
        (SpeechRejectedError('unsupported_audio', 'Формат записи не поддерживается.'), 415, 'unsupported_audio'),
        (SpeechRejectedError('too_long', 'Запись слишком длинная.'), 413, 'too_long'),
        (SpeechRejectedError('empty_audio', 'Запись пустая.'), 422, 'empty_audio'),
        (SpeechRejectedError('empty_transcript', 'В записи не распознано речи.'), 422, 'empty_transcript'),
    ],
)
async def test_transcribe_maps_rejections_to_http(
    monkeypatch: pytest.MonkeyPatch, error: SpeechRejectedError, status: int, code: str
) -> None:
    """Отказы записи не выглядят как сбой сервера."""

    def _transcribe(*_: Any, **__: Any) -> str:
        raise error

    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(transcribe=_transcribe))

    async with _client() as client:
        response = await client.post('/api/transcribe', content=b'audio', headers={**_HEADERS, **_cookie()})

    assert response.status_code == status
    assert response.json()['code'] == code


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
