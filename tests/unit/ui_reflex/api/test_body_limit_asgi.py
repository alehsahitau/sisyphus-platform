"""Потоковый лимит тела API: chunked и заниженный `Content-Length` дают 413."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus
from src.infrastructure.config.api import ApiRateLimitSection, ApiSettings
from src.ui_reflex.api.router import build_api_app

if TYPE_CHECKING:
    from collections.abc import Sequence

    from starlette.types import ASGIApp, Message, Scope

_TOKEN = 'sid-token-' + 'x' * 32
_HEADERS = {
    'origin': 'https://app.example',
    'x-sisyphus-csrf': '1',
    'cookie': f'__Host-sisyphus_sid={_TOKEN}',
    'content-type': 'application/json',
}
_CHUNKS = [b'{"text":"', b'x' * 40_000, b'y' * 40_000, b'"}']


class _NeverCalled:
    """Сценарий, который не должен вызываться при отказе лимита."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls = 0

    async def execute(self, *args: object, **kwargs: object) -> object:
        self.calls += 1
        raise AssertionError(f'{self.name} не должен вызываться после отказа лимита')


def _principal() -> AuthenticatedSessionDTO:
    """Проверенный cookie-principal без PII."""
    return AuthenticatedSessionDTO(
        user_id='u-1',
        username='alice',
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
        locale='ru',
    )


def _app(monkeypatch: pytest.MonkeyPatch, *, route_kind: str) -> tuple[ASGIApp, _NeverCalled]:
    """Собрать API-приложение с подменённым контейнером для выбранного маршрута."""
    scenario = _NeverCalled('сценарий')
    auth_service = SimpleNamespace(resolve=_resolve_principal)

    if route_kind == 'token':
        container = SimpleNamespace(
            auth_service=auth_service,
            create_api_token_use_case=scenario,
        )
        monkeypatch.setattr('src.ui_reflex.api.auth.get_app_container', lambda: container)
        monkeypatch.setattr('src.ui_reflex.api.tokens_routes.get_app_container', lambda: container)
    else:
        container = SimpleNamespace(
            auth_service=auth_service,
            accept_turn_use_case=scenario,
        )
        monkeypatch.setattr('src.ui_reflex.api.auth.get_app_container', lambda: container)
        monkeypatch.setattr('src.ui_reflex.api.writes.common.get_app_container', lambda: container)
    app = build_api_app(ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=False)))
    return app, scenario


async def _resolve_principal(_token: str) -> AuthenticatedSessionDTO:
    """Fake-сервис сессий: cookie принадлежит тестовому владельцу."""
    return _principal()


async def _post(
    app: ASGIApp,
    path: str,
    *,
    headers: dict[str, str],
    chunks: Sequence[bytes],
) -> tuple[int, dict[str, str], dict[str, Any]]:
    """Выполнить POST напрямую в ASGI с управляемыми receive-чанками."""
    raw_headers = [(name.lower().encode('latin-1'), value.encode('latin-1')) for name, value in headers.items()]
    scope: Scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'http_version': '1.1',
        'method': 'POST',
        'scheme': 'https',
        'path': path,
        'raw_path': path.encode('latin-1'),
        'query_string': b'',
        'root_path': '',
        'headers': raw_headers,
        'client': ('127.0.0.1', 12345),
        'server': ('app.example', 443),
    }
    pending = list(chunks)

    async def receive() -> Message:
        if not pending:
            return {'type': 'http.disconnect'}
        chunk = pending.pop(0)
        return {'type': 'http.request', 'body': chunk, 'more_body': bool(pending)}

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    await app(scope, receive, send)
    start = next(message for message in sent if message['type'] == 'http.response.start')
    body = b''.join(message.get('body', b'') for message in sent if message['type'] == 'http.response.body')
    response_headers = {
        name.decode('latin-1').lower(): value.decode('latin-1') for name, value in start.get('headers', [])
    }
    return int(start['status']), response_headers, json.loads(body)


@pytest.mark.parametrize(
    ('route_kind', 'path', 'extra_headers'),
    [
        ('turn', '/conversations/c-1/turns', {'idempotency-key': 'k-1'}),
        ('token', '/tokens', {}),
    ],
)
@pytest.mark.parametrize(
    'framing',
    [
        {},  # chunked: Content-Length отсутствует
        {'content-length': '5'},  # заниженный заявленный размер
    ],
)
async def test_stream_over_limit_returns_413(
    monkeypatch: pytest.MonkeyPatch,
    route_kind: str,
    path: str,
    extra_headers: dict[str, str],
    framing: dict[str, str],
) -> None:
    """Фактический поток сверх лимита не превращается в 500/пустой ввод."""
    # Arrange
    app, scenario = _app(monkeypatch, route_kind=route_kind)
    headers = {**_HEADERS, **extra_headers, **framing}

    # Act
    status, response_headers, payload = await _post(app, path, headers=headers, chunks=_CHUNKS)

    # Assert
    assert status == 413
    assert payload['code'] == 'payload_too_large'
    assert response_headers.get('cache-control') == 'no-store'
    assert scenario.calls == 0
