"""Адаптеры поиска: Exa поверх HttpConfig и типизированные повторы ddgs."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

import httpx
import pytest
from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

from src.application.errors import SourceUnavailableError
from src.application.search.limits import MAX_SEARCH_DOMAINS
from src.infrastructure.http.settings import HttpConfig
from src.infrastructure.search import ddgs as ddgs_module
from src.infrastructure.search.ddgs import DdgsSearchProvider, _normalize_domains, _site_filter
from src.infrastructure.search.exa import ExaSearchProvider
from src.infrastructure.search.http_client import build_search_http_client


def _http_config(**overrides: Any) -> HttpConfig:
    """HTTP-политика с быстрыми повторами для unit-тестов."""
    values: dict[str, Any] = {
        'timeout': 5.0,
        'attempts': 1,
        'backoff_factor': 0.0,
        'jitter_factor': 0.0,
    }
    values.update(overrides)
    return HttpConfig(**values)


def _exa(handler: httpx.MockTransport, **config: Any) -> ExaSearchProvider:
    return ExaSearchProvider(
        api_key='secret-key',
        base_url='https://api.exa.ai',
        http_config=_http_config(**config),
        transport=handler,
    )


def _ddg(**config: Any) -> DdgsSearchProvider:
    return DdgsSearchProvider(
        http_config=_http_config(**config),
        region='wt-wt',
        safesearch='moderate',
        backend='duckduckgo',
        fallback_backend='yahoo',
        wikipedia_region='ru-ru',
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
                        'url': 'https://example.com/page',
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


async def test_exa_retries_500_via_shared_policy() -> None:
    """Exa повторяет 500 из общего RetryTransport, а не локального цикла."""
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(500, json={})
        return httpx.Response(200, json={'results': [{'title': 'T', 'url': 'https://example.com'}]})

    provider = _exa(httpx.MockTransport(handler), attempts=2)
    results = await provider.search('python', max_results=10)

    assert calls == 2
    assert results[0].url == 'https://example.com'


async def test_exa_attempts_one_does_not_retry_500() -> None:
    """`HttpConfig.attempts=1` — ровно один запрос без повторов."""
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, json={})

    provider = _exa(httpx.MockTransport(handler), attempts=1)
    with pytest.raises(SourceUnavailableError):
        await provider.search('python', max_results=10)
    assert calls == 1


async def test_search_http_client_uses_http_config_verify_limits_and_no_env_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Клиент поиска берёт verify/limits/таймаут из HttpConfig и не читает proxy env."""
    captured: dict[str, Any] = {}
    real_transport = httpx.AsyncHTTPTransport

    def _transport(*_args: Any, **kwargs: Any) -> httpx.AsyncHTTPTransport:
        captured.update(kwargs)
        return real_transport()

    monkeypatch.setattr('src.infrastructure.http.http_factory.httpx.AsyncHTTPTransport', _transport)
    config = HttpConfig(
        timeout=7.5,
        attempts=2,
        verify_ssl=False,
        limits={'max_connections': 17, 'max_keepalive_connections': 3, 'keepalive_expiry': 5.0},
    )

    client = build_search_http_client(base_url='https://api.exa.ai', config=config)

    try:
        assert captured['verify'] is False
        assert captured['limits'].max_connections == 17
        assert client.timeout.read == 7.5
        assert client._trust_env is False
    finally:
        await client.aclose()


async def test_search_client_retries_only_post_from_config_statuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Поисковый клиент ретраит POST по статусам конфига плюс 500 и не ретраит GET."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == 'POST' and len(calls) == 1:
            return httpx.Response(500)
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        'src.infrastructure.http.http_factory.httpx.AsyncHTTPTransport',
        lambda *_args, **_kwargs: httpx.MockTransport(handler),
    )
    config = _http_config(attempts=2, retry_statuses=frozenset({503}))
    client = build_search_http_client(base_url='https://api.exa.ai', config=config)

    try:
        post = await client.post('/search', json={})
        get_calls_before = len(calls)
        get = await client.get('/other')
    finally:
        await client.aclose()

    assert post.status_code == 200
    assert calls[:2] == ['POST', 'POST']
    assert get.status_code == 200
    assert len(calls) - get_calls_before == 1
    assert get_calls_before == 2


async def test_exa_without_key_is_critical() -> None:
    provider = ExaSearchProvider(
        api_key='',
        base_url='https://api.exa.ai',
        http_config=_http_config(),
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
    results = await _ddg().search('python', max_results=10, include_domains=('example.com',))
    assert [item.url for item in results] == ['https://example.com/a']


async def test_ddg_domain_filter_matches_host_not_substring(monkeypatch: pytest.MonkeyPatch) -> None:
    """`example.com.evil.test` и URL с query-подстрокой не проходят фильтр домена."""

    def fake_search(**_: Any) -> list[dict[str, Any]]:
        return [
            {'title': 'ok', 'href': 'https://example.com/a', 'body': 'text'},
            {'title': 'sub', 'href': 'https://sub.example.com/b', 'body': 'text'},
            {'title': 'evil-suffix', 'href': 'https://example.com.evil.test/c', 'body': 'text'},
            {'title': 'evil-query', 'href': 'https://evil.test/?next=example.com', 'body': 'text'},
            {'title': 'evil-userinfo', 'href': 'https://example.com@evil.test/d', 'body': 'text'},
            {'title': 'not-subdomain', 'href': 'https://notexample.com/e', 'body': 'text'},
        ]

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    results = await _ddg().search('python', max_results=10, include_domains=('example.com',))
    assert [item.url for item in results] == ['https://example.com/a', 'https://sub.example.com/b']


async def test_ddg_domain_limit_is_shared() -> None:
    """Список доменов ограничен общим пределом, даже если пришёл длиннее."""
    domains = tuple(f'd{index}.example' for index in range(8))

    scoped = _site_filter(_normalize_domains(domains))

    assert scoped.count('site:') == MAX_SEARCH_DOMAINS


async def test_ddg_empty_result_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_search(**_: Any) -> list[dict[str, Any]]:
        raise DDGSException('No results found.')

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    assert await _ddg(attempts=2).search('nothing', max_results=10) == ()


async def test_ddg_runtime_error_with_no_results_text_is_not_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подстрока «No results found.» в чужом исключении не делает его пустой выдачей."""

    def fake_search(**_: Any) -> list[dict[str, Any]]:
        raise RuntimeError('No results found.')

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    with pytest.raises(SourceUnavailableError) as caught:
        await _ddg(attempts=1).search('nothing', max_results=10)
    assert caught.value.details['critical'] is False


async def test_ddg_generic_ddgs_exception_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """Терминальная ошибка движка не повторяется, в отличие от таймаута/лимита."""
    calls = 0

    def fake_search(**_: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        raise DDGSException('engine returned malformed page')

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    provider = DdgsSearchProvider(
        http_config=_http_config(attempts=3),
        region='wt-wt',
        safesearch='moderate',
        backend='duckduckgo',
    )
    with pytest.raises(SourceUnavailableError):
        await provider.search('python', max_results=10)
    assert calls == 1


@pytest.mark.parametrize(
    'error',
    [
        TimeoutException('slow'),
        RatelimitException('limit'),
        DDGSException(TimeoutException('wrapped')),
    ],
)
async def test_ddg_typed_transient_exceptions_are_retried(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    calls = 0

    def fake_search(**_: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise error
        return [{'title': 'A', 'href': 'https://example.com/a', 'body': 'ok'}]

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    results = await _ddg(attempts=2).search('python', max_results=10)

    assert len(results) == 1
    assert calls == 2


async def test_ddg_timeout_bounds_wait_without_blocking_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Истёкший таймаут возвращает отказ, не дожидаясь зависшего потока ddgs."""
    release = threading.Event()
    started = threading.Event()

    def fake_search(**_: Any) -> list[dict[str, Any]]:
        started.set()
        release.wait(timeout=5.0)
        return []

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    provider = _ddg(timeout=0.05, attempts=1)
    clock = time.monotonic()
    try:
        with pytest.raises(SourceUnavailableError):
            await asyncio.wait_for(provider.search('python', max_results=10), timeout=2.0)
    finally:
        release.set()
    elapsed = time.monotonic() - clock

    assert started.is_set()
    assert elapsed < 1.0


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
            raise DDGSException('No results found.')
        return [{'title': 'A', 'href': 'https://example.com/a', 'body': 'ok'}]

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    provider = _ddg(attempts=1)

    results = await provider.search('python', max_results=10)

    assert [item.url for item in results] == ['https://example.com/a']
    assert seen == ['duckduckgo', 'yahoo']


async def test_ddg_both_engines_empty_return_empty_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """Оба движка пусты — честный пустой результат, а не исключение."""

    def fake_search(**_: Any) -> list[dict[str, Any]]:
        raise DDGSException('No results found.')

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    assert await _ddg(attempts=1).search('nothing', max_results=10) == ()


async def test_ddg_fallback_failure_keeps_empty_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустой основной движок и сбой второго — пустая выдача, а не `unavailable`."""

    def fake_search(**kwargs: Any) -> list[dict[str, Any]]:
        if kwargs.get('backend') == 'duckduckgo':
            raise DDGSException('No results found.')
        raise TimeoutException('slow')

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    assert await _ddg(attempts=1).search('nothing', max_results=10) == ()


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
    results = await _ddg(attempts=1).search('python', max_results=10)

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
    provider = _ddg(attempts=1)

    results = await provider.search('теория игр', max_results=5, engine='wikipedia')

    assert seen == ['wikipedia']
    # Регион Википедии задаёт языковой поддомен: для обычного веба он не годится.
    assert regions == ['ru-ru']
    assert [item.url for item in results] == ['https://ru.wikipedia.org/wiki/Теория_игр']


async def test_ddg_timeout_reaches_sync_call_as_bounded_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_search(**kwargs: Any) -> list[dict[str, Any]]:
        seen.update(kwargs)
        return []

    monkeypatch.setattr(ddgs_module, '_search_sync', fake_search)
    await _ddg(timeout=2.4, attempts=1).search('python', max_results=10)

    assert seen['timeout'] == 3
