"""Metadata/link-local запрещены в пользовательских провайдерах даже при allow_private."""

from __future__ import annotations

import socket
from typing import Any

import pytest

from src.agent_core.models.errors import ProviderConfigError
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider, validate_user_base_url
from src.infrastructure.http import http_factory
from src.infrastructure.llm import user_models
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines


def _resolver(address: str) -> Any:
    """Вернуть fake `getaddrinfo`, резолвящий любой хост в заданный адрес."""

    def _resolve(_host: str, *_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        family = socket.AF_INET6 if ':' in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, '', (address, 0))]

    return _resolve


def _provider(
    *, base_url: str, allow_private: bool, compatibility: LLMCompatibility = LLMCompatibility.OLLAMA
) -> UserLLMProvider:
    return UserLLMProvider(
        provider_id='custom',
        user_id='usr-1',
        label='Custom',
        base_url=base_url,
        compatibility=compatibility,
        default_model='qwen3:8b',
        allow_private=allow_private,
    )


@pytest.mark.parametrize(
    'url',
    [
        'http://169.254.169.254/latest/meta-data',
        'http://169.254.0.1/v1',
        'http://[fe80::1]/v1',
        'http://[fd00:ec2::254]/v1',
        'http://metadata/',
        'http://metadata.google.internal/v1',
        'http://[::ffff:169.254.169.254]/v1',
        'http://[64:ff9b::169.254.169.254]/v1',
        'http://[2002:a9fe:a9fe::]/v1',
    ],
)
def test_validate_user_base_url_rejects_metadata_even_with_allow_private(url: str) -> None:
    """Чекбокс allow_private не открывает metadata/link-local и их IPv6-обёртки."""
    with pytest.raises(ValueError, match='запрещены'):
        validate_user_base_url(url, allow_private=True)


@pytest.mark.parametrize(
    'url',
    [
        'http://127.0.0.1:11434/v1',
        'http://localhost:11434/v1',
        'http://10.0.0.5:11434/v1',
        'http://192.168.1.20:8000/v1',
        'http://[::1]:11434/v1',
        'http://[fd00::1]:11434/v1',
        'http://printer.local:8080/v1',
    ],
)
def test_validate_user_base_url_allows_private_and_loopback_with_flag(url: str) -> None:
    """Локальная модель на RFC1918/loopback остаётся доступной при allow_private."""
    assert validate_user_base_url(url, allow_private=True) == url.rstrip('/')


def test_build_user_model_rejects_metadata_dns_with_allow_private(monkeypatch: pytest.MonkeyPatch) -> None:
    """DNS-имя, ведущее в metadata, отклоняется при allow_private до сборки клиента."""
    # Arrange
    buf, _ = _capture_json_logs()
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('169.254.169.254'))

    # Act / Assert
    with pytest.raises(ProviderConfigError, match='внутренний'):
        user_models.build_user_chat_model(
            _provider(base_url='https://metadata-alias.example/v1', allow_private=True),
            model='qwen3:8b',
            api_key='',
        )

    records = [
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'пользовательский провайдер отклонён сетевой политикой'
    ]
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['reason'] == 'unsafe_url'


def test_build_user_model_allows_private_dns_with_allow_private(monkeypatch: pytest.MonkeyPatch) -> None:
    """DNS-имя в RFC1918 при allow_private собирается в модель без сети."""
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('10.0.0.7'))
    mock_transport = lambda *_args, **_kwargs: http_factory.httpx.MockTransport(  # noqa: E731 - тестовый транспорт
        lambda _request: http_factory.httpx.Response(200)
    )
    monkeypatch.setattr(http_factory.httpx, 'HTTPTransport', mock_transport)
    monkeypatch.setattr(http_factory.httpx, 'AsyncHTTPTransport', mock_transport)

    model = user_models.build_user_chat_model(
        _provider(base_url='http://private-llm.example:11434', allow_private=True),
        model='qwen3:8b',
        api_key='',
    )

    assert model is not None


async def test_probe_rejects_metadata_dns_with_allow_private_before_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probe не создаёт HTTP-клиент, если DNS с allow_private ведёт в metadata."""
    # Arrange
    buf, _ = _capture_json_logs()
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('169.254.169.254'))
    called = False

    def _fail_client(**_kwargs: object) -> object:
        nonlocal called
        called = True
        raise AssertionError('HTTP-клиент не должен создаваться')

    monkeypatch.setattr(user_models, 'create_guarded_async_client', _fail_client)

    # Act
    result = await user_models.probe_user_provider(
        _provider(base_url='https://metadata-alias.example/v1', allow_private=True),
        api_key='',
    )

    # Assert
    assert result == (False, 'connection_failed')
    assert called is False
    records = [
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'проверка пользовательского провайдера отклонена сетевой политикой'
    ]
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['reason'] == 'unsafe_url'


async def test_probe_static_metadata_with_allow_private_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Статический metadata-хост отклоняется при probe даже с allow_private."""
    monkeypatch.setattr(
        user_models,
        'create_guarded_async_client',
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError('HTTP-клиент не должен создаваться')),
    )

    result = await user_models.probe_user_provider(
        _provider(base_url='http://metadata.google.internal/v1', allow_private=True),
        api_key='',
    )

    assert result == (False, 'connection_failed')


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _FakeClient:
    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    async def get(self, _path: str) -> _Response:
        return _Response(self.status_code)

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


@pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
async def test_probe_treats_redirect_response_as_request_failure(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    """Guarded probe не следует редиректу и не выдаёт 3xx за успешный ответ."""
    monkeypatch.setattr(
        'src.infrastructure.http.url_guard.socket.getaddrinfo',
        _resolver('93.184.216.34'),
    )
    monkeypatch.setattr(user_models, 'create_guarded_async_client', lambda **_kwargs: _FakeClient(status))

    result = await user_models.probe_user_provider(
        _provider(
            base_url='https://llm.example.com/v1', allow_private=False, compatibility=LLMCompatibility.OPENAI_CHAT
        ),
        api_key='sk-test',
    )

    assert result == (False, 'request_failed')
