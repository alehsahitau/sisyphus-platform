"""Сетевая политика домена: один список запретов для всех внешних вызовов.

Тесты фиксируют нормализацию имени и поведение трёх потребителей: список
запретов не должен снова разъехаться по модулям.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.domain.llm_provider import validate_user_base_url
from src.domain.mcp import validate_server_url
from src.domain.net_policy import FORBIDDEN_HOSTS, FORBIDDEN_SUFFIXES, MAX_URL_CHARS, is_forbidden_host
from src.infrastructure.http.url_guard import UrlGuard

_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    'host',
    ['localhost', 'LOCALHOST', 'localhost.', 'metadata', 'metadata.google.internal', 'printer.local', 'db.internal'],
)
def test_internal_hosts_are_forbidden_after_normalisation(host: str) -> None:
    """Регистр и точка в конце имени не обходят запрет."""
    assert is_forbidden_host(host) is True


@pytest.mark.parametrize('host', ['example.com', 'api.openai.com', 'metadata.example.com', 'local.example'])
def test_public_hosts_stay_allowed(host: str) -> None:
    """Публичные имена не попадают под запрет по подстроке."""
    assert is_forbidden_host(host) is False


def test_provider_and_mcp_share_the_same_deny_list() -> None:
    """Провайдер и MCP отклоняют внутренние адреса одной проверкой."""
    for url in ('https://localhost./v1', 'https://metadata.google.internal/v1', 'https://printer.local/v1'):
        with pytest.raises(ValueError, match='запрещены'):
            validate_user_base_url(url, allow_private=False)
        with pytest.raises(ValueError, match='запрещены'):
            validate_server_url(url)


def test_ssrf_guard_rejects_internal_names_before_dns() -> None:
    """Гард отклоняет внутреннее имя сразу, не полагаясь на DNS-ответ."""
    guard = UrlGuard()
    with pytest.raises(Exception, match='внутренние адреса'):
        guard.validate('https://localhost./page')


@pytest.mark.parametrize(
    'host',
    ['127.0.0.1.', '10.0.0.1.', '192.168.1.1.', '169.254.169.254.'],
)
def test_trailing_dot_does_not_bypass_ip_check(host: str) -> None:
    """Точка в конце IP-литерала не обходит запрет приватного адреса.

    Разбор URL сохраняет завершающую точку, а `ipaddress` её не принимает:
    без нормализации адрес попадал в разрешённые у LLM-провайдера.
    """
    url = f'http://{host}/v1'
    with pytest.raises(ValueError, match='запрещены'):
        validate_user_base_url(url, allow_private=False)
    with pytest.raises(ValueError, match='запрещены'):
        validate_server_url(f'https://{host}/v1')
    with pytest.raises(Exception, match='запрещены'):
        UrlGuard().validate(f'https://{host}/page')


def test_url_length_limit_has_one_value() -> None:
    """Предел длины URL общий для провайдера и MCP-сервера."""
    assert MAX_URL_CHARS == 2048


def test_deny_list_is_not_duplicated_in_consumers() -> None:
    """Список запретов объявлен только в политике, а не копией в каждом модуле."""
    offenders: list[str] = []
    consumers = (
        _ROOT / 'src' / 'domain' / 'llm_provider.py',
        _ROOT / 'src' / 'domain' / 'mcp.py',
        _ROOT / 'src' / 'infrastructure' / 'http' / 'url_guard.py',
    )
    for path in consumers:
        source = path.read_text(encoding='utf-8')
        if 'metadata.google.internal' in source or FORBIDDEN_SUFFIXES[0] in source:
            offenders.append(str(path.relative_to(_ROOT)))

    assert offenders == [], offenders
    assert 'metadata.google.internal' in FORBIDDEN_HOSTS
