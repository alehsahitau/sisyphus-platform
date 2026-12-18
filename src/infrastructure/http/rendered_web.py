"""Браузерный рендер публичных страниц: недоверенный веб, который не отдаётся curl'ом.

Зачем: современные SPA-страницы рендерят содержимое на клиенте, поэтому
`HttpPublicWeb` получает пустой каркас. Здесь тот же текст снимается из уже
отрисованной страницы.

Границы:
    * тот же SSRF-гард, что у HTTP-адаптера, но проверяется **каждый** запрос
      страницы, включая субресурсы и redirect'ы;
    * отдельный контекст без cookies, без пользовательского профиля, без диска;
    * никаких кликов и ввода — только навигация и чтение;
    * текст остаётся недоверенным, сигналы — эвристика, а не приговор.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

from src.application.errors import SourceUnavailableError
from src.application.search.dto import FetchedDocument
from src.infrastructure.http.limits import FIRST_ERROR_STATUS, MAX_TEXT_CHARS
from src.infrastructure.http.url_guard import UrlGuard, html_to_text
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from playwright.async_api import Route

__all__ = ['PlaywrightPublicWeb', 'RenderedPublicWeb']

_log = get_logger(__name__)

#: Сколько браузерных контекстов допускается одновременно на процесс.
_MAX_CONCURRENT_RENDERS = 2

#: Схемы, которые не выходят в сеть и не проверяются гардом.
_INERT_SCHEMES = ('data:', 'blob:', 'about:')

#: Браузер обещает только чтение: изменяющие методы не должны уходить в сеть.
_READ_ONLY_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})

_render_slots: asyncio.Semaphore | None = None


def _slots() -> asyncio.Semaphore:
    """Ленивый семафор на процесс: браузер тяжёлый, параллелить бесконечно нельзя."""
    global _render_slots  # noqa: PLW0603 - один семафор на процесс
    if _render_slots is None:
        _render_slots = asyncio.Semaphore(_MAX_CONCURRENT_RENDERS)
    return _render_slots


async def _guard_request(
    route: Route,
    guard: UrlGuard,
    *,
    request_url: str,
) -> None:
    """Проверить каждый запрос страницы и оборвать внутренние адреса.

    Разрешены только читающие методы: JavaScript недоверенной страницы не должен
    инициировать POST/PUT/DELETE, даже если агент не кликал и не вводил текст.
    """
    if request_url.startswith(_INERT_SCHEMES):
        await route.continue_()
        return
    method = str(getattr(route.request, 'method', 'GET')).upper()
    if method not in _READ_ONLY_METHODS:
        _log.warning(
            'браузерный запрос заблокирован: не read-only метод',
            extra={'method': method, 'host': urlsplit(request_url).hostname or ''},
        )
        await route.abort()
        return
    try:
        guard.validate(request_url)
        await guard.ensure_public_host(request_url)
    except SourceUnavailableError as exc:
        _log.warning(
            'браузерный запрос заблокирован гардом',
            extra={'host': urlsplit(request_url).hostname or '', 'reason': str(exc)[:120]},
        )
        await route.abort()
        return
    await route.continue_()


async def _block_websocket(web_socket: Any) -> None:
    """Закрыть WebSocket недоверенной страницы, не соединяясь с сервером.

    `context.route('**/*')` перехватывает только HTTP-запросы; без отдельного
    обработчика страница могла бы через `new WebSocket()` обойти SSRF-гард и
    read-only-ограничение. Обработчик не вызывает `connect_to_server()`, поэтому
    соединения наверх не происходит, а клиентская сторона закрывается кодом
    policy violation.
    """
    url = str(getattr(web_socket, 'url', '') or '')
    _log.warning('браузерный WebSocket заблокирован', extra={'host': urlsplit(url).hostname or ''})
    try:
        await web_socket.close(code=1008, reason='websocket blocked')
    except Exception as exc:  # noqa: BLE001 - отказ закрытия не должен пропускать соединение
        _log.warning('браузерный WebSocket: закрытие не удалось', extra={'error_type': type(exc).__name__})


class PlaywrightPublicWeb:
    """`PublicWebPort` поверх headless Chromium: навигация + чтение, без действий."""

    def __init__(
        self,
        *,
        timeout_sec: float = 20.0,
        settle_ms: int = 800,
        max_chars: int = MAX_TEXT_CHARS,
        extra_allowed_hosts: frozenset[str] = frozenset(),
    ) -> None:
        """Собрать рендерер.

        Args:
            timeout_sec: Таймаут навигации.
            settle_ms: Сколько ждать после `domcontentloaded` для догрузки данных.
            max_chars: Верхняя граница текста в ответе.
            extra_allowed_hosts: Исключения гарда; только для тестов и локальной разработки.
        """
        self._timeout_ms = int(timeout_sec * 1000)
        self._settle_ms = settle_ms
        self._max_chars = max_chars
        self._extra = extra_allowed_hosts

    async def fetch(self, url: str, *, max_chars: int = MAX_TEXT_CHARS) -> FetchedDocument:
        """Отрисовать страницу и вернуть её текст, заголовок и сигналы.

        Raises:
            SourceUnavailableError: Браузер недоступен, навигация не удалась или
                страница отдала HTTP-ошибку.
        """
        guard = UrlGuard(extra_allowed_hosts=self._extra)
        target = guard.validate(url)
        await guard.ensure_public_host(target)

        async_playwright = _load_playwright()
        limit = min(max_chars, self._max_chars)
        async with _slots(), async_playwright() as playwright:
            try:
                browser = await playwright.chromium.launch(headless=True, args=['--disable-dev-shm-usage'])
            except Exception as exc:
                _log.warning(
                    'Chromium недоступен для рендера',
                    extra={'host': urlsplit(target).hostname, 'error_type': type(exc).__name__},
                )
                raise SourceUnavailableError(
                    'Браузерный рендер недоступен: установите Chromium (playwright install chromium).'
                ) from exc
            try:
                context = await browser.new_context(java_script_enabled=True)
                route_web_socket = getattr(context, 'route_web_socket', None)
                if route_web_socket is None:
                    # Fail-closed: без перехвата WebSocket страница обошла бы
                    # SSRF-гард через `new WebSocket()`.
                    _log.warning(
                        'браузерный рендер недоступен: нет API блокировки WebSocket',
                        extra={'host': urlsplit(target).hostname},
                    )
                    raise SourceUnavailableError('Браузерный рендер недоступен: не удалось заблокировать WebSocket.')
                await route_web_socket('**/*', _block_websocket)
                await context.route(
                    '**/*',
                    _route_handler(guard),
                )
                page = await context.new_page()
                response = await page.goto(target, wait_until='domcontentloaded', timeout=self._timeout_ms)
                status = response.status if response is not None else 0
                if status >= FIRST_ERROR_STATUS:
                    _log.warning(
                        'браузерный источник вернул ошибку',
                        extra={'host': urlsplit(target).hostname, 'status': status},
                    )
                    raise SourceUnavailableError(f'Источник вернул HTTP {status}.')
                await _settle(page, self._settle_ms)
                text = await _page_text(page)
                title = (await page.title()).strip()
                final_url = page.url
            finally:
                await browser.close()

        text = text[:limit]
        _log.debug(
            'браузерный рендер завершён',
            extra={'host': urlsplit(final_url).hostname, 'status': status, 'chars': len(text)},
        )
        return FetchedDocument(
            url=url,
            final_url=final_url,
            status_code=status or 200,
            mime_type='text/html',
            text=text,
            content_hash=sha256(text.encode('utf-8')).hexdigest(),
            truncated=len(text) == limit,
            fetched_at=datetime.now(tz=UTC).isoformat(),
            metadata={
                'final_url': final_url,
                'render_engine': 'playwright',
                'title': title,
            },
        )


def _route_handler(guard: UrlGuard) -> Callable[[Route], Awaitable[None]]:
    """Собрать обработчик маршрутизации с гардом."""

    async def handler(route: Route) -> None:
        await _guard_request(route, guard, request_url=route.request.url)

    return handler


def _load_playwright() -> Any:
    """Ленивый импорт: `playwright` не должен ломать импорт модуля."""
    try:
        from playwright.async_api import async_playwright  # noqa: PLC0415 - опциональная зависимость
    except ImportError as exc:  # pragma: no cover - зависит от окружения
        raise SourceUnavailableError('Браузерный рендер недоступен: пакет playwright не установлен.') from exc
    return async_playwright


async def _settle(page: Any, settle_ms: int) -> None:
    """Дождаться сетевой тишины, но не считать её обязательной."""
    try:
        await page.wait_for_load_state('networkidle', timeout=settle_ms)
    except Exception:  # noqa: BLE001 - страница может никогда не «успокоиться»
        await page.wait_for_timeout(min(settle_ms, 300))


async def _page_text(page: Any) -> str:
    """Текст отрисованной страницы: body, иначе весь HTML без тегов."""
    try:
        return str(await page.inner_text('body'))
    except Exception:  # noqa: BLE001 - у страницы может не быть body
        return html_to_text(await page.content())


class _Fetcher(Protocol):
    """Минимальный контракт адаптера публичного чтения."""

    async def fetch(self, url: str, *, max_chars: int = ...) -> FetchedDocument:
        """Загрузить документ по URL."""
        ...


class RenderedPublicWeb:
    """HTTP-first с браузерным fallback: рендер только там, где он нужен.

    Рендер дорогой (процесс + память + секунды), поэтому сначала пробуем httpx.
    Если текста мало, страница почти наверняка клиентская — тогда включается Chromium.
    """

    def __init__(
        self,
        *,
        http: _Fetcher,
        browser: _Fetcher,
        min_text_chars: int = 600,
    ) -> None:
        """Собрать композит.

        Args:
            http: Быстрый HTTP-адаптер (`PublicWebPort`).
            browser: Браузерный адаптер (`PublicWebPort`).
            min_text_chars: Порог, ниже которого HTTP-текст считается каркасом.
        """
        self._http = http
        self._browser = browser
        self._min_text_chars = min_text_chars

    async def fetch(self, url: str, *, max_chars: int = MAX_TEXT_CHARS) -> FetchedDocument:
        """Загрузить документ, при необходимости дорисовав его браузером."""
        document = await self._http.fetch(url, max_chars=max_chars)
        if len(document.text.strip()) >= self._min_text_chars:
            return document
        try:
            rendered = await self._browser.fetch(url, max_chars=max_chars)
        except Exception as exc:  # noqa: BLE001 - fallback не должен отменять чтение
            _log.info(
                'браузерный fallback не удался, остаётся HTTP-текст',
                extra={'error_type': type(exc).__name__, 'host': urlsplit(url).hostname or ''},
            )
            metadata = dict(document.metadata)
            metadata['render_fallback'] = type(exc).__name__
            return _with_metadata(document, metadata)
        if len(rendered.text.strip()) <= len(document.text.strip()):
            return document
        metadata = dict(rendered.metadata)
        metadata['http_text_chars'] = len(document.text)
        return _with_metadata(rendered, metadata)


def _with_metadata(document: FetchedDocument, metadata: dict[str, Any]) -> FetchedDocument:
    """Вернуть копию документа с новыми метаданными."""
    return FetchedDocument(
        url=document.url,
        final_url=document.final_url,
        status_code=document.status_code,
        mime_type=document.mime_type,
        text=document.text,
        content_hash=document.content_hash,
        truncated=document.truncated,
        fetched_at=document.fetched_at,
        metadata=metadata,
    )
