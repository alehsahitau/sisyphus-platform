"""Сборка общего веб-доступа: поиск и SSRF-safe чтение публичных страниц."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.search.service import SearchPolicy, WebSearchService
from src.infrastructure.http.public_web import HttpPublicWeb
from src.infrastructure.http.rendered_web import PlaywrightPublicWeb, RenderedPublicWeb
from src.infrastructure.http.settings import HttpConfig
from src.infrastructure.search.ddgs import DdgsSearchProvider
from src.infrastructure.search.exa import ExaSearchProvider
from src.infrastructure.search.settings import SearchConfig

if TYPE_CHECKING:
    from src.application.search.ports import PublicWebPort, WebSearchUsagePort

__all__ = ['build_public_web', 'build_web_search_service']


def build_web_search_service(
    *,
    config: SearchConfig | None = None,
    usage: WebSearchUsagePort,
) -> WebSearchService | None:
    """Собрать `WebSearchService` по конфигу или вернуть `None`, если поиск выключен."""
    search_config = config or SearchConfig.load()
    providers: dict[str, Any] = {}
    if search_config.ddg_available:
        providers['ddg'] = DdgsSearchProvider(
            timeout_sec=search_config.ddg_timeout_sec,
            attempts=search_config.ddg_attempts,
            backoff_factor=search_config.ddg_backoff_factor,
            jitter_factor=search_config.ddg_jitter_factor,
            region=search_config.ddg_region,
            safesearch=search_config.ddg_safesearch,
            backend=search_config.ddg_backend,
            fallback_backend=search_config.ddg_fallback_backend,
            wikipedia_region=search_config.ddg_wikipedia_region,
        )
    if search_config.exa_available:
        providers['exa'] = ExaSearchProvider(
            api_key=search_config.exa_api_key_value,
            base_url=search_config.exa_base_url,
            timeout_sec=search_config.exa_timeout_sec,
            attempts=search_config.exa_attempts,
            backoff_factor=search_config.exa_backoff_factor,
            jitter_factor=search_config.exa_jitter_factor,
        )
    if not search_config.enabled or not providers:
        return None
    return WebSearchService(
        providers=providers,
        usage=usage,
        policy=SearchPolicy(
            exa_calls_per_conversation=search_config.exa_calls_per_conversation,
            results_per_call=search_config.results_per_call,
            max_query_chars=search_config.max_query_chars,
            circuit_failure_threshold=search_config.circuit_failure_threshold,
            circuit_cooldown_sec=search_config.circuit_cooldown_sec,
        ),
    )


def build_public_web(*, config: HttpConfig | None = None) -> PublicWebPort:
    """Собрать HTTP-адаптер публичного веба с браузерным fallback по конфигу."""
    http_config = config or HttpConfig.load()
    http = HttpPublicWeb(timeout_sec=http_config.timeout)
    if not http_config.browser.render_js:
        return http
    return RenderedPublicWeb(
        http=http,
        browser=PlaywrightPublicWeb(
            timeout_sec=http_config.browser.timeout_sec,
            settle_ms=http_config.browser.settle_ms,
        ),
        min_text_chars=http_config.browser.min_text_chars,
    )
