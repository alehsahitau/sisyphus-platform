"""Адаптеры поиска: параметры Exa и повторы ddgs."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from src.application.errors import SourceUnavailableError
from src.infrastructure.search import ddgs as ddgs_module
from src.infrastructure.search.ddgs import DdgsSearchProvider
from src.infrastructure.search.exa import ExaSearchProvider


def _exa(handler: httpx.MockTransport) -> ExaSearchProvider:
    return ExaSearchProvider(
        api_key='secret-key',
        base_url='https://api.exa.ai',
        timeout_sec=5.0,
        attempts=1,
        backoff_factor=0.0,
        jitter_factor=0.0,
        transport=handler,
    )


async def test_exa_request_uses_ten_highlights() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured['url'] = str(request.url)
        captured['auth'] = request.headers.get('authorization')
        captured['body'] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                'results': [
                    {
                        'title': 'Python release notes',
                        'url': 'https://example.com/job',
                        'publishedDate': '2026-01-01',
                        'highlights': ['нужен Python', 'и SQL'],
                    }
                ]
            },
        )

    provider = _exa(httpx.MockTransport(handler))
    results = await provider.search('python', max_results=10)
    assert captured['url'].endswith('/search')
    assert captured['auth'] == 'Bearer secret-key'
    assert captured['body']['numResults'] == 10
    assert captured['body']['contents'] == {'highlights': True}
    assert captured['body']['type'] == 'auto'
    assert results[0].snippet == 'нужен Python и SQL'


async def test_exa_auth_error_is_critical() -> None:
    provider = _exa(httpx.MockTransport(lambda request: httpx.Response(401, json={'error': 'bad key'})))
    with pytest.raises(SourceUnavailableError) as caught:
        await provider.search('python', max_results=10)
    assert caught.value.details['critical'] is True


async def test_exa_server_error_is_transient() -> None:
    provider = _exa(httpx.MockTransport(lambda request: httpx.Response(503, json={})))
    with pytest.raises(SourceUnavailableError) as caught:
        await provider.search('python', max_results=10)
    assert caught.value.details['critical'] is False


async def test_exa_without_key_is_critical() -> None:
    provider = ExaSearchProvider(
        api_key='',
        base_url='https://api.exa.ai',
        timeout_sec=5.0,
        attempts=1,
        backoff_factor=0.0,
        jitter_factor=0.0,
    )
    with pytest.raises(SourceUnavailableError) as caught:
        await provider.search('python', max_results=10)
    assert caught.value.details['critical'] is True


async def test_ddg_parses_and_filters_domains(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_search(**_: Any) -> list[dict[str, Any]]:
        return [
            {'title': 'A', 'href': 'https://example.com/a', 'body': 'text'},
            {'title': 'B', 'href': 'https://other.org/b', 'body': 'text'},
        ]

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    provider = DdgsSearchProvider(
        timeout_sec=5.0,
        attempts=1,
        backoff_factor=0.0,
        jitter_factor=0.0,
        region='wt-wt',
        safesearch='moderate',
        backend='duckduckgo',
    )
    results = await provider.search('python', max_results=10, include_domains=('example.com',))
    assert [item.url for item in results] == ['https://example.com/a']


async def test_ddg_empty_result_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_search(**_: Any) -> list[dict[str, Any]]:
        raise RuntimeError('No results found.')

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    provider = DdgsSearchProvider(
        timeout_sec=5.0,
        attempts=2,
        backoff_factor=0.0,
        jitter_factor=0.0,
        region='wt-wt',
        safesearch='moderate',
        backend='duckduckgo',
    )
    assert await provider.search('nothing', max_results=10) == ()


async def test_ddg_retries_transient_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {'count': 0}

    def fake_search(**_: Any) -> list[dict[str, Any]]:
        calls['count'] += 1
        if calls['count'] == 1:
            raise TimeoutError('slow')
        return [{'title': 'A', 'href': 'https://example.com', 'body': 'ok'}]

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    provider = DdgsSearchProvider(
        timeout_sec=5.0,
        attempts=2,
        backoff_factor=0.0,
        jitter_factor=0.0,
        region='wt-wt',
        safesearch='moderate',
        backend='duckduckgo',
    )
    results = await provider.search('python', max_results=10)
    assert len(results) == 1
    assert calls['count'] == 2


async def test_ddg_empty_primary_engine_uses_fallback_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустая выдача основного движка не считается ответом: пробуется второй.

    DuckDuckGo отдаёт бот-челлендж как `No results found.`, и без второго движка
    поиск выглядел рабочим, но всегда пустым.
    """
    seen: list[str] = []

    def fake_search(**kwargs: Any) -> list[dict[str, Any]]:
        backend = str(kwargs.get('backend'))
        seen.append(backend)
        if backend == 'duckduckgo':
            raise RuntimeError('No results found.')
        return [{'title': 'A', 'href': 'https://example.com/a', 'body': 'ok'}]

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    provider = DdgsSearchProvider(
        timeout_sec=5.0,
        attempts=1,
        backoff_factor=0.0,
        jitter_factor=0.0,
        region='wt-wt',
        safesearch='moderate',
        backend='duckduckgo',
        fallback_backend='yahoo',
    )

    results = await provider.search('python', max_results=10)

    assert [item.url for item in results] == ['https://example.com/a']
    assert seen == ['duckduckgo', 'yahoo']


async def test_ddg_both_engines_empty_return_empty_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """Оба движка пусты — честный пустой результат, а не исключение."""

    def fake_search(**_: Any) -> list[dict[str, Any]]:
        raise RuntimeError('No results found.')

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    provider = DdgsSearchProvider(
        timeout_sec=5.0,
        attempts=1,
        backoff_factor=0.0,
        jitter_factor=0.0,
        region='wt-wt',
        safesearch='moderate',
        backend='duckduckgo',
        fallback_backend='yahoo',
    )

    assert await provider.search('nothing', max_results=10) == ()


async def test_ddg_fallback_failure_keeps_empty_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустой основной движок и сбой второго — пустая выдача, а не `unavailable`."""

    def fake_search(**kwargs: Any) -> list[dict[str, Any]]:
        if kwargs.get('backend') == 'duckduckgo':
            raise RuntimeError('No results found.')
        raise TimeoutError('slow')

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    provider = DdgsSearchProvider(
        timeout_sec=5.0,
        attempts=1,
        backoff_factor=0.0,
        jitter_factor=0.0,
        region='wt-wt',
        safesearch='moderate',
        backend='duckduckgo',
        fallback_backend='yahoo',
    )

    assert await provider.search('nothing', max_results=10) == ()


async def test_ddg_empty_list_uses_fallback_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустой список (а не исключение) тоже уводит запрос на резервный движок."""
    seen: list[str] = []

    def fake_search(**kwargs: Any) -> list[dict[str, Any]]:
        backend = str(kwargs.get('backend'))
        seen.append(backend)
        if backend == 'duckduckgo':
            return []
        return [{'title': 'A', 'href': 'https://example.com/a', 'body': 'ok'}]

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    provider = DdgsSearchProvider(
        timeout_sec=5.0,
        attempts=1,
        backoff_factor=0.0,
        jitter_factor=0.0,
        region='wt-wt',
        safesearch='moderate',
        backend='duckduckgo',
        fallback_backend='yahoo',
    )

    results = await provider.search('python', max_results=10)

    assert [item.url for item in results] == ['https://example.com/a']
    assert seen == ['duckduckgo', 'yahoo']


async def test_ddg_explicit_engine_disables_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явный движок не подменяется резервным: иначе источник был бы другим."""
    seen: list[str] = []

    regions: list[str] = []

    def fake_search(**kwargs: Any) -> list[dict[str, Any]]:
        seen.append(str(kwargs.get('backend')))
        regions.append(str(kwargs.get('region')))
        return [{'title': 'Теория игр', 'href': 'https://ru.wikipedia.org/wiki/Теория_игр', 'body': 'ok'}]

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    provider = DdgsSearchProvider(
        timeout_sec=5.0,
        attempts=1,
        backoff_factor=0.0,
        jitter_factor=0.0,
        region='wt-wt',
        safesearch='moderate',
        backend='duckduckgo',
        fallback_backend='yahoo',
        wikipedia_region='ru-ru',
    )

    results = await provider.search('теория игр', max_results=5, engine='wikipedia')

    assert seen == ['wikipedia']
    # Регион Википедии задаёт языковой поддомен: для обычного веба он не годится.
    assert regions == ['ru-ru']
    assert [item.url for item in results] == ['https://ru.wikipedia.org/wiki/Теория_игр']
