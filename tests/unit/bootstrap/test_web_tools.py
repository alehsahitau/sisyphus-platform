"""Generic web-инструменты benchmark-сборки: web_search и fetch_page."""

from __future__ import annotations

from typing import Any

from langchain_core.runnables import RunnableConfig

from src.application.errors import SourceUnavailableError
from src.application.search.dto import FetchedDocument, SearchResponse, SearchResult
from src.application.search.service import WebSearchService
from src.bootstrap.factories.web_access import build_public_web, build_web_search_service
from src.bootstrap.tools.web_tools import build_fetch_page_tool, build_web_search_tool, build_web_tools
from src.infrastructure.http.public_web import HttpPublicWeb
from src.infrastructure.http.rendered_web import RenderedPublicWeb
from src.infrastructure.http.settings import BrowserSection, HttpConfig
from src.infrastructure.search.settings import SearchConfig
from tests.support.storage import InMemoryWebSearchUsageRepository

_CONFIG = RunnableConfig(configurable={'user_id': 'benchmark', 'thread_id': 'conv-1', 'run_id': 'run-1'})


class _SearchService:
    """Фейковый сервис поиска для проверки generic-алиаса."""

    async def search(self, **_: Any) -> SearchResponse:
        return SearchResponse(
            results=(SearchResult(title='T', url='https://example.com/a', snippet='S'),),
            provider='ddg',
            ordinal=1,
        )


class _Fetcher:
    """Фейковый SSRF-safe fetcher с управляемым результатом/ошибкой."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, int]] = []

    async def fetch(self, url: str, *, max_chars: int = 12000) -> FetchedDocument:
        self.calls.append((url, max_chars))
        if self.error is not None:
            raise self.error
        return FetchedDocument(
            url=url,
            final_url='https://example.com/final',
            status_code=200,
            mime_type='text/html',
            text='Page text',
            content_hash='abc',
            truncated=True,
            fetched_at='2026-12-17T00:00:00Z',
            metadata={'title': 'Example'},
        )


async def test_web_search_tool_uses_generic_name_and_untrusted_envelope() -> None:
    """`web_search` сохраняет поисковый envelope, provenance и не раскрывает провайдера."""
    tool = build_web_search_tool(_SearchService())  # ty: ignore[invalid-argument-type]  # тестовый двойник _SearchService

    envelope = await tool.ainvoke({'query': 'current prices'}, config=_CONFIG)

    assert tool.name == 'web_search'
    assert envelope['status'] == 'ok'
    assert envelope['provenance']['trust_level'] == 'untrusted_data'
    assert envelope['data']['results'][0]['url'] == 'https://example.com/a'
    assert 'provider' not in envelope['data']


async def test_fetch_page_tool_returns_text_and_maps_ssrf_refusal() -> None:
    """`fetch_page` отдаёт текст и превращает отказ SSRF/сети в source_unavailable."""
    fetcher = _Fetcher()
    tool = build_fetch_page_tool(fetcher)

    ok = await tool.ainvoke({'url': 'https://example.com/page', 'max_chars': 500}, config=_CONFIG)
    denied = await tool.ainvoke({'url': 'https://example.com/page'}, config=RunnableConfig(configurable={}))
    refused = await build_fetch_page_tool(_Fetcher(error=SourceUnavailableError('blocked'))).ainvoke(
        {'url': 'https://example.com/page'},
        config=_CONFIG,
    )

    assert tool.name == 'fetch_page'
    assert ok['status'] == 'ok'
    assert ok['data']['text'] == 'Page text'
    assert ok['data']['metadata'] == {'title': 'Example'}
    assert ok['truncated'] is True
    assert ok['provenance']['trust_level'] == 'untrusted_data'
    assert fetcher.calls == [('https://example.com/page', 500)]
    assert denied['status'] == 'denied'
    assert denied['error_code'] == 'unauthenticated'
    assert refused['status'] == 'error'
    assert refused['error_code'] == 'source_unavailable'


def test_web_tools_are_optional_and_access_factory_builds_both_implementations() -> None:
    """`build_web_tools` пропускает отсутствующие части; фабрика выбирает HTTP/browser."""
    service = build_web_search_service(
        config=SearchConfig(enabled=True, ddg_enabled=True, exa_enabled=False),
        usage=InMemoryWebSearchUsageRepository(),
    )
    assert isinstance(service, WebSearchService)
    assert (
        build_web_search_service(
            config=SearchConfig(enabled=False, ddg_enabled=False, exa_enabled=False),
            usage=InMemoryWebSearchUsageRepository(),
        )
        is None
    )

    assert isinstance(build_public_web(config=HttpConfig(browser=BrowserSection(render_js=False))), HttpPublicWeb)
    assert isinstance(build_public_web(config=HttpConfig(browser=BrowserSection(render_js=True))), RenderedPublicWeb)
    assert len(build_web_tools(search_service=service, fetcher=_Fetcher())) == 2
    assert build_web_tools() == ()
