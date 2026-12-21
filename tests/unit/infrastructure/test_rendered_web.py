"""Браузерный рендер публичных страниц: fallback, составной адаптер и SSRF-гард."""

from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest

from src.application.errors import SourceUnavailableError
from src.application.search.dto import FetchedDocument
from src.infrastructure.http import rendered_web
from src.infrastructure.http.public_web import HttpPublicWeb
from src.infrastructure.http.rendered_web import (
    PlaywrightPublicWeb,
    RenderedPublicWeb,
    _guard_request,
)
from src.infrastructure.http.url_guard import UrlGuard
from src.infrastructure.runtime import run_compatible

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator


@pytest.fixture(autouse=True)
def _reset_shared_browser(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать общий Chromium и browser loop процесса между тестами."""
    monkeypatch.setattr(rendered_web, '_shared', None)
    yield
    if rendered_web._browser_runtime is not None:
        asyncio.run(rendered_web._shutdown_browser_runtime())


#: Страница, которая отдаёт требования только после выполнения JS.
_JS_PAGE = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Senior Python Engineer</title></head>
<body>
<div id="root">Loading…</div>
<script>
  const requirements = Array.from(
    {length: 40},
    () => 'Requirements: Python, PostgreSQL, Kubernetes, LLM, observability.'
  ).join(' ');
  document.getElementById('root').innerHTML =
    '<h1>Senior Python Engineer</h1><p>' + requirements + '</p>' +
    '<a href="/apply">Apply now for this job</a>';
</script>
</body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    """Отдаёт `_JS_PAGE` на любой путь."""

    def do_GET(self) -> None:
        """Ответить страницей с клиентским рендером."""
        body = _JS_PAGE.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - сигнатура BaseHTTPRequestHandler
        """Не засорять вывод тестов."""
        del format, args


@contextmanager
def _local_page() -> Generator[str]:
    """Поднять локальный сервер и вернуть URL страницы."""
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_address[1]}/job'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _document(text: str, *, engine: str = 'http', metadata: dict[str, object] | None = None) -> FetchedDocument:
    """Собрать документ для фейкового адаптера."""
    return FetchedDocument(
        url='https://example.com/job',
        final_url='https://example.com/job',
        status_code=200,
        mime_type='text/html',
        text=text,
        content_hash='a' * 64,
        metadata={'render_engine': engine, **(metadata or {})},
    )


class _FakeWeb:
    """Фейковый `PublicWebPort` с заданным ответом или ошибкой."""

    def __init__(self, *, text: str = '', error: Exception | None = None) -> None:
        self._text = text
        self._error = error
        self.calls = 0
        self.max_chars_calls: list[int] = []

    async def fetch(self, url: str, *, max_chars: int = 20_000) -> FetchedDocument:
        """Вернуть документ с тем же лимитом, что получил бы реальный адаптер."""
        self.calls += 1
        self.max_chars_calls.append(max_chars)
        if self._error is not None:
            raise self._error
        text = self._text[:max_chars]
        return _document(text, engine='playwright' if len(text) > 600 else 'http')


async def test_composite_keeps_http_text_when_it_is_rich() -> None:
    """Если HTTP-текст достаточный, браузер не запускается."""
    http = _FakeWeb(text='x' * 2000)
    browser = _FakeWeb(text='y' * 2000)
    web = RenderedPublicWeb(http=http, browser=browser, min_text_chars=600)

    document = await web.fetch('https://example.com/job')

    assert document.text.startswith('x')
    assert browser.calls == 0


async def test_composite_renders_js_shell() -> None:
    """Пустой каркас заменяется отрисованной страницей."""
    http = _FakeWeb(text='Loading…')
    browser = _FakeWeb(text='Rendered requirements ' * 100)
    web = RenderedPublicWeb(http=http, browser=browser, min_text_chars=600)

    document = await web.fetch('https://example.com/job')

    assert document.text.startswith('Rendered')
    assert document.metadata['render_engine'] == 'playwright'
    assert document.metadata['http_text_chars'] == len('Loading…')


async def test_composite_survives_browser_failure() -> None:
    """Сбой браузера не отменяет чтение: остаётся HTTP-текст с причиной."""
    http = _FakeWeb(text='Loading…')
    browser = _FakeWeb(error=SourceUnavailableError('нет chromium'))
    web = RenderedPublicWeb(http=http, browser=browser, min_text_chars=600)

    document = await web.fetch('https://example.com/job')

    assert document.text == 'Loading…'
    assert document.metadata['render_fallback'] == 'SourceUnavailableError'


async def test_composite_respects_max_chars() -> None:
    """Лимит символов доходит до обоих адаптеров и реально ограничивает результат."""
    http = _FakeWeb(text='short')
    browser = _FakeWeb(text='R' * 5000)
    web = RenderedPublicWeb(http=http, browser=browser, min_text_chars=10)

    document = await web.fetch('https://example.com/job', max_chars=1000)

    assert http.max_chars_calls == [1000]
    assert browser.max_chars_calls == [1000]
    assert document.text == 'R' * 1000


async def test_composite_keeps_http_text_when_browser_is_shorter() -> None:
    """Короткий браузерный рендер не заменяет более полный HTTP-текст."""
    http = _FakeWeb(text='Loading…')
    browser = _FakeWeb(text='R')
    web = RenderedPublicWeb(http=http, browser=browser, min_text_chars=600)

    document = await web.fetch('https://example.com/job')

    assert document.text == 'Loading…'
    assert 'http_text_chars' not in document.metadata


async def test_composite_aclose_closes_browser_renderer() -> None:
    """Закрытие композита передаёт `aclose()` браузерному адаптеру."""
    closed: list[str] = []

    class _ClosableWeb(_FakeWeb):
        async def aclose(self) -> None:
            closed.append('browser')

    web = RenderedPublicWeb(http=_FakeWeb(text='short'), browser=_ClosableWeb(text='R'), min_text_chars=600)

    await web.aclose()

    assert closed == ['browser']


async def test_browser_rejects_private_host_without_allowlist() -> None:
    """SSRF: localhost запрещён до запуска браузера."""
    web = PlaywrightPublicWeb()

    with pytest.raises(SourceUnavailableError):
        await web.fetch('http://127.0.0.1/secret')


@pytest.mark.browser
def test_browser_renders_js_page_end_to_end() -> None:
    """Страница, требующая JS, читается браузером поверх рабочего SelectorLoop."""
    with _local_page() as url:
        allowed = frozenset({urlsplit(url).netloc})

        async def _scenario() -> tuple[str, FetchedDocument | None, str | None]:
            http_text = (await HttpPublicWeb(extra_allowed_hosts=allowed).fetch(url)).text
            web = PlaywrightPublicWeb(extra_allowed_hosts=allowed)
            rendered: FetchedDocument | None = None
            failure: str | None = None
            try:
                try:
                    rendered = await web.fetch(url)
                except SourceUnavailableError as exc:
                    failure = exc.message
            finally:
                await web.aclose()
            return http_text, rendered, failure

        http_text, rendered, failure = run_compatible(_scenario())
        if failure is not None:
            pytest.skip(f'Chromium недоступен: {failure}')
        assert rendered is not None

    assert 'Kubernetes' not in http_text
    assert len(rendered.text) > len(http_text)
    assert 'Kubernetes' in rendered.text
    assert rendered.metadata['title'] == 'Senior Python Engineer'


async def test_browser_blocks_non_readonly_request() -> None:
    """JavaScript страницы не может отправить POST через read-only браузер."""

    class _Route:
        def __init__(self) -> None:
            self.request = SimpleNamespace(url='https://example.com/api', method='POST')
            self.aborted = False
            self.continued = False

        async def abort(self) -> None:
            self.aborted = True

        async def continue_(self) -> None:
            self.continued = True

    route = _Route()
    await _guard_request(route, UrlGuard(), request_url=route.request.url)  # ty: ignore[invalid-argument-type]  # тестовый двойник Route

    assert route.aborted is True
    assert route.continued is False


class _FakeWebSocket:
    """Фейковый `WebSocketRoute`: без соединения с сервером."""

    def __init__(self) -> None:
        self.url = 'wss://evil.example/socket'
        self.closed: tuple[int | None, str | None] | None = None
        self.connected = False

    def connect_to_server(self) -> None:
        """Соединение с сервером запрещено для недоверенной страницы."""
        self.connected = True
        raise AssertionError('WebSocket не должен соединяться с сервером')

    async def close(self, *, code: int | None = None, reason: str | None = None) -> None:
        """Запомнить код закрытия."""
        self.closed = (code, reason)


class _FakePage:
    """Минимальная страница для `PlaywrightPublicWeb.fetch`."""

    def __init__(self) -> None:
        self.url = 'https://example.com/job'
        self.closed = False

    async def goto(self, url: str, *, wait_until: str, timeout: int) -> SimpleNamespace:  # noqa: ASYNC109
        """Вернуть успешный ответ навигации."""
        del url, wait_until, timeout
        return SimpleNamespace(status=200)

    async def wait_for_load_state(self, state: str, *, timeout: int) -> None:  # noqa: ASYNC109
        """Сетевую тишину считаем достигнутой."""
        del state, timeout

    async def inner_text(self, selector: str) -> str:
        """Отдать текст страницы."""
        del selector
        return 'Rendered requirements'

    async def title(self) -> str:
        """Заголовок страницы."""
        return 'Job'

    async def close(self) -> None:
        """Закрыть страницу."""
        self.closed = True


class _FakeContext:
    """Контекст браузера: фиксирует HTTP- и WebSocket-маршруты."""

    def __init__(self) -> None:
        self.route_calls: list[tuple[str, Any]] = []
        self.websocket_calls: list[tuple[str, Any]] = []
        self.page = _FakePage()
        self.page_created = False
        self.closed = False

    async def route(self, pattern: str, handler: Any) -> None:
        """Запомнить HTTP-обработчик."""
        self.route_calls.append((pattern, handler))

    async def route_web_socket(self, pattern: str, handler: Any) -> None:
        """Запомнить WebSocket-обработчик."""
        self.websocket_calls.append((pattern, handler))

    async def new_page(self) -> _FakePage:
        """Создать страницу."""
        self.page_created = True
        return self.page

    async def close(self) -> None:
        """Закрыть контекст."""
        self.closed = True


class _FakeBrowser:
    """Браузер с одним контекстом."""

    def __init__(self, context: _FakeContext) -> None:
        self.context = context
        self.closed = False

    def is_connected(self) -> bool:
        """Браузер считается живым, пока его не закрыли."""
        return not self.closed

    async def new_context(self, *, java_script_enabled: bool) -> _FakeContext:
        """Вернуть контекст."""
        del java_script_enabled
        return self.context

    async def close(self) -> None:
        """Отметить закрытие."""
        self.closed = True


class _FakePlaywrightRuntime:
    """Контекстный менеджер `async_playwright()`."""

    def __init__(self, browser: _FakeBrowser) -> None:
        self._browser = browser

    async def __aenter__(self) -> SimpleNamespace:
        async def _launch(**_: object) -> _FakeBrowser:
            return self._browser

        return SimpleNamespace(chromium=SimpleNamespace(launch=_launch))

    async def __aexit__(self, *args: object) -> None:
        del args


async def test_browser_registers_websocket_blocker(monkeypatch: pytest.MonkeyPatch) -> None:
    """WebSocket-обход SSRF-гарда закрыт: обработчик регистрируется до страницы."""
    context = _FakeContext()
    browser = _FakeBrowser(context)
    monkeypatch.setattr(
        'src.infrastructure.http.rendered_web._load_playwright',
        lambda: lambda: _FakePlaywrightRuntime(browser),
    )

    async def _noop_ensure(self: object, url: str) -> None:
        del self, url

    monkeypatch.setattr(UrlGuard, 'ensure_public_host', _noop_ensure)
    web = PlaywrightPublicWeb()

    document = await web.fetch('https://example.com/job')

    assert document.text == 'Rendered requirements'
    assert context.websocket_calls
    pattern, handler = context.websocket_calls[0]
    assert pattern == '**/*'
    web_socket = _FakeWebSocket()
    await handler(web_socket)
    assert web_socket.connected is False
    assert web_socket.closed == (1008, 'websocket blocked')
    assert context.closed is True
    assert context.page.closed is True
    assert browser.closed is False

    await web.aclose()
    assert browser.closed is True


async def test_browser_fails_closed_without_websocket_route_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без `route_web_socket` браузерный рендер отказывает до создания страницы."""

    context = _FakeContext()
    setattr(context, 'route_web_socket', None)  # noqa: B010 - имитируем старый Playwright без API
    browser = _FakeBrowser(context)
    monkeypatch.setattr(
        'src.infrastructure.http.rendered_web._load_playwright',
        lambda: lambda: _FakePlaywrightRuntime(browser),
    )

    async def _noop_ensure(self: object, url: str) -> None:
        del self, url

    monkeypatch.setattr(UrlGuard, 'ensure_public_host', _noop_ensure)
    web = PlaywrightPublicWeb()

    with pytest.raises(SourceUnavailableError):
        await web.fetch('https://example.com/job')

    assert context.page_created is False
    assert context.closed is True
    assert browser.closed is True


async def test_url_guard_rechecks_dns_after_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверенный хост перепроверяется после TTL, а не считается доверенным вечно."""
    now = [100.0]
    calls: list[str] = []

    def _resolve(host: str, *args: object, **kwargs: object) -> list[tuple[object, ...]]:
        del args, kwargs
        calls.append(host)
        return [(2, 1, 6, '', ('93.184.216.34', 0))]

    monkeypatch.setattr('src.infrastructure.http.url_guard.socket.getaddrinfo', _resolve)
    guard = UrlGuard()
    guard._monotonic = lambda: now[0]

    await guard.ensure_public_host('https://example.com/job')
    now[0] += 31.0
    await guard.ensure_public_host('https://example.com/job')

    assert calls == ['example.com', 'example.com']
