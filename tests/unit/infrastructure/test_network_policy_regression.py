"""Регрессии сетевой политики: DNS-имена и альтернативные IPv4 не обходят SSRF-гард."""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING

import pytest

from src.agent_core.models.errors import ProviderConfigError
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider, validate_user_base_url
from src.domain.mcp import validate_server_url
from src.infrastructure.http.url_guard import UrlGuard
from src.infrastructure.llm import user_models
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

if TYPE_CHECKING:
    from collections.abc import Callable


def _resolver(address: str) -> Callable[..., list[tuple[object, ...]]]:
    """Вернуть fake `getaddrinfo`, резолвящий любой хост в заданный адрес."""

    def _resolve(_host: str, *_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        family = socket.AF_INET6 if ':' in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, '', (address, 0))]

    return _resolve


def _provider(*, base_url: str, compatibility: LLMCompatibility = LLMCompatibility.OPENAI_CHAT) -> UserLLMProvider:
    return UserLLMProvider(
        provider_id='custom',
        user_id='usr-1',
        label='Custom',
        base_url=base_url,
        compatibility=compatibility,
        default_model='gpt-5',
    )


@pytest.mark.parametrize(
    'url',
    [
        'http://127.1/v1',
        'http://0x7f000001/v1',
        'http://2130706433/v1',
        'http://0177.0.0.1/v1',
        'http://foo.localhost/v1',
        'http://metadata/',
        'https://metadata.google.internal/v1',
    ],
)
def test_llm_provider_static_validation_rejects_alternative_loopback_forms(url: str) -> None:
    """Альтернативная запись IPv4 и `*.localhost` не проходят как доменные имена."""
    with pytest.raises(ValueError, match='запрещены'):
        validate_user_base_url(url, allow_private=False)


@pytest.mark.parametrize(
    'url',
    [
        'https://[64:ff9b::127.0.0.1]/v1',
        'https://[64:ff9b::169.254.169.254]/v1',
        'https://[64:ff9b:1::1]/v1',
        'https://[::ffff:127.0.0.1]/v1',
        'https://[2002:7f00:1::]/v1',
        'https://127.1/v1',
        'https://0x7f000001/v1',
        'https://foo.localhost/v1',
    ],
)
def test_mcp_validation_rejects_nat64_embedded_and_alternative_ip_forms(url: str) -> None:
    """MCP использует единый `is_forbidden_ip`, а не `is_global`."""
    with pytest.raises(ValueError, match='запрещены'):
        validate_server_url(url)


def test_mcp_still_accepts_public_domain_and_public_ipv6() -> None:
    """Публичные адреса остаются допустимыми."""
    assert validate_server_url('https://mcp.example.com/mcp') == 'https://mcp.example.com/mcp'
    assert validate_server_url('https://[2606:4700:4700::1111]/mcp') == 'https://[2606:4700:4700::1111]/mcp'


@pytest.mark.parametrize('host', ['127.1', '0x7f000001', '2130706433', '0177.0.0.1'])
def test_url_guard_rejects_alternative_ipv4_literals(host: str) -> None:
    """SSRF-гард отклоняет альтернативную запись IPv4 до сетевого запроса."""
    with pytest.raises(Exception, match='запрещены'):
        UrlGuard().validate(f'http://{host}/page')


def test_build_user_chat_model_rejects_dns_name_resolving_to_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """DNS-имя, ведущее в loopback (nip.io), не собирается в модель."""
    buf, _ = _capture_json_logs()
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('127.0.0.1'))

    with pytest.raises(ProviderConfigError, match='внутренний'):
        user_models.build_user_chat_model(
            _provider(base_url='https://127.0.0.1.nip.io/v1'),
            model='gpt-5',
            api_key='test-key',
        )

    records = [
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'пользовательский провайдер отклонён сетевой политикой'
    ]
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['reason'] == 'unsafe_url'
    assert '127.0.0.1' not in str(records[0])


def test_build_user_chat_model_rejects_metadata_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """DNS-имя, ведущее в link-local metadata, не собирается в модель."""
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('169.254.169.254'))

    with pytest.raises(ProviderConfigError, match='внутренний'):
        user_models.build_user_chat_model(
            _provider(base_url='https://metadata-alias.example/v1'),
            model='gpt-5',
            api_key='test-key',
        )


async def test_probe_rejects_dns_name_resolving_to_loopback_before_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probe не делает HTTP-запрос, если DNS хоста ведёт в loopback."""
    buf, _ = _capture_json_logs()
    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolver('127.0.0.1'))
    calls = 0

    class _FailClient:
        def __init__(self, **_kwargs: object) -> None:
            nonlocal calls
            calls += 1
            raise AssertionError('HTTP-клиент не должен создаваться для внутреннего адреса')

    monkeypatch.setattr(user_models, 'create_guarded_async_client', _FailClient)

    result = await user_models.probe_user_provider(
        _provider(base_url='https://127.0.0.1.nip.io/v1'),
        api_key='sk-test',
    )

    assert result == (False, 'connection_failed')
    assert calls == 0
    records = [
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'проверка пользовательского провайдера отклонена сетевой политикой'
    ]
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['reason'] == 'unsafe_url'
    assert '127.0.0.1' not in str(records[0])
