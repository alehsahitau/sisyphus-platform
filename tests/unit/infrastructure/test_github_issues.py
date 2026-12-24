"""GitHub Issues adapter: успех, типизированные отказы и сверка по маркеру."""

from __future__ import annotations

import httpx
import pytest

from src.application.support.ports import IssuePublishError
from src.infrastructure.github.issues import GitHubIssuesClient

_REPO = 'owner/repo'
_TOKEN = 'ghp_test'  # noqa: S105 - тестовый PAT


def _client(handler: object) -> GitHubIssuesClient:
    """Собрать клиент с MockTransport: production-код не ходит в сеть."""
    return GitHubIssuesClient(
        token=_TOKEN,
        repo=_REPO,
        api_url='https://api.github.test',
        transport=httpx.MockTransport(handler),  # ty: ignore[invalid-argument-type]  # тестовый двойник object
    )


async def test_create_issue_returns_number_and_url() -> None:
    """Успешный ответ GitHub превращается в IssueRef."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={'number': 42, 'html_url': 'https://github.test/owner/repo/issues/42'})

    issue = await _client(handler).create_issue(title='[failed] agent', body='body', labels=('support',))

    assert issue.number == 42
    assert issue.url.endswith('/issues/42')
    assert seen[0].headers['authorization'] == f'Bearer {_TOKEN}'
    assert seen[0].url.path == '/repos/owner/repo/issues'


async def test_create_issue_maps_unauthorized_to_forbidden() -> None:
    """401 — отказ токена, не повтор."""
    client = _client(lambda _request: httpx.Response(401, json={'message': 'Bad credentials'}))

    with pytest.raises(IssuePublishError) as error:
        await client.create_issue(title='t', body='b', labels=())

    assert error.value.code == 'forbidden'
    assert error.value.retryable is False


async def test_create_issue_maps_forbidden_to_permission_error() -> None:
    """403 без rate-limit — отказ прав, а не временный сбой."""
    client = _client(lambda _request: httpx.Response(403, json={'message': 'Forbidden'}))

    with pytest.raises(IssuePublishError) as error:
        await client.create_issue(title='t', body='b', labels=())

    assert error.value.code == 'forbidden'
    assert error.value.retryable is False


async def test_create_issue_maps_rate_limited_403_to_source_unavailable() -> None:
    """403 с исчерпанным rate-limit — временный отказ."""
    client = _client(
        lambda _request: httpx.Response(403, headers={'X-RateLimit-Remaining': '0'}, json={'message': 'limit'})
    )

    with pytest.raises(IssuePublishError) as error:
        await client.create_issue(title='t', body='b', labels=())

    assert error.value.code == 'source_unavailable'
    assert error.value.retryable is True


async def test_create_issue_timeout_is_unknown_outcome() -> None:
    """Таймаут POST не доказывает, что issue не создан."""

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException('timeout')

    with pytest.raises(IssuePublishError) as error:
        await _client(handler).create_issue(title='t', body='b', labels=())

    assert error.value.code == 'unknown_outcome'
    assert error.value.retryable is False


async def test_find_issue_by_marker_returns_first_item() -> None:
    """Сверка unknown находит issue по маркеру в теле."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={'items': [{'number': 7, 'html_url': 'https://github.test/owner/repo/issues/7'}]},
        )

    issue = await _client(handler).find_issue(marker='sisyphus-op:abc')

    assert issue is not None
    assert issue.number == 7
    assert seen[0].url.params['q'] == 'repo:owner/repo in:body "sisyphus-op:abc"'


async def test_find_issue_returns_none_for_empty_search() -> None:
    """Пустой поиск — не ошибка, а отсутствие созданного issue."""
    client = _client(lambda _request: httpx.Response(200, json={'items': []}))

    assert await client.find_issue(marker='sisyphus-op:abc') is None


def test_support_config_rejects_http_api_url() -> None:
    """PAT не может уйти по открытому HTTP: `api_url` обязан быть HTTPS."""
    from src.infrastructure.config.support import GithubSection, SupportConfig  # noqa: PLC0415 - конфиг проверяется точечно

    with pytest.raises(ValueError, match='https'):
        GithubSection(api_url='http://api.github.com')
    with pytest.raises(ValueError, match='https'):
        SupportConfig(github=GithubSection(api_url='http://127.0.0.1:8080'))

    section = GithubSection(api_url='https://github.enterprise/api/v3/')
    assert section.api_url == 'https://github.enterprise/api/v3'


def test_github_client_rejects_http_api_url() -> None:
    """Прямой клиент тоже не принимает HTTP-endpoint."""
    with pytest.raises(ValueError, match='https'):
        GitHubIssuesClient(token=_TOKEN, repo=_REPO, api_url='http://api.github.test')


async def test_github_client_reuses_trust_env_false_client() -> None:
    """Клиент один на адаптер, не читает proxy env и закрывается явно."""
    client = _client(lambda _request: httpx.Response(200, json={'items': []}))

    http_client = client._client()

    assert http_client._trust_env is False
    assert client._client() is http_client
    await client.aclose()
    assert http_client.is_closed
