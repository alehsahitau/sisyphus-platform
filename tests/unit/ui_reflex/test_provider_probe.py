"""Проверка ключа провайдера отдаёт машинную причину, а не готовый RU-текст."""

from __future__ import annotations

import socket
from typing import Any

import httpx
import pytest

from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.infrastructure.llm import user_models


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probe проверяет DNS хоста; unit-тест не зависит от внешнего резолвера."""

    def _resolve(_host: str, *_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))]

    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolve)


def _provider(compatibility: LLMCompatibility = LLMCompatibility.OPENAI_CHAT) -> UserLLMProvider:
    return UserLLMProvider(
        provider_id='custom',
        user_id='usr-1',
        label='Custom',
        base_url='https://llm.example.com/v1',
        compatibility=compatibility,
        default_model='gpt-5',
    )


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def _client(
    monkeypatch: pytest.MonkeyPatch, *, response: _Response | None = None, error: Exception | None = None
) -> None:
    class _FakeClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def get(self, _path: str) -> _Response:
            if error is not None:
                raise error
            assert response is not None
            return response

    monkeypatch.setattr(user_models.httpx, 'AsyncClient', _FakeClient)


@pytest.mark.parametrize(
    ('status', 'expected'),
    [
        (200, (True, 'answered')),
        (401, (False, 'invalid_key')),
        (403, (False, 'invalid_key')),
        (404, (None, 'models_unavailable')),
        (500, (False, 'request_failed')),
    ],
)
async def test_probe_maps_http_status_to_machine_reason(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    expected: tuple[bool | None, str],
) -> None:
    _client(monkeypatch, response=_Response(status))

    result = await user_models.probe_user_provider(_provider(), api_key='sk-test')

    assert result == expected


async def test_probe_maps_connection_error_to_machine_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch, error=httpx.ConnectError('connection refused'))

    result = await user_models.probe_user_provider(_provider(), api_key='sk-test')

    assert result == (False, 'connection_failed')


async def test_probe_without_key_returns_machine_reason() -> None:
    result = await user_models.probe_user_provider(_provider(), api_key='  ')

    assert result == (False, 'missing_key')
