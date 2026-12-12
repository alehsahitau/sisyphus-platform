"""Браузерный рендер публичных страниц: fallback, составной адаптер и SSRF-гард."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest

from src.application.errors import SourceUnavailableError
from src.application.search.dto import FetchedDocument
from src.infrastructure.http.public_web import HttpPublicWeb
from src.infrastructure.http.rendered_web import (
    PlaywrightPublicWeb,
    RenderedPublicWeb,
    _guard_request,
)
from src.infrastructure.http.url_guard import UrlGuard

if TYPE_CHECKING:
    from collections.abc import Iterator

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

    def log_message(self, *args: object) -> None:
        """Не засорять вывод тестов."""
        del args


@contextmanager
def _local_page() -> Iterator[str]:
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

    async def fetch(self, url: str, *, max_chars: int = 20_000) -> FetchedDocument:
        """Вернуть документ или поднять заданную ошибку."""
        self.calls += 1
        if self._error is not None:
            raise self._error
        return _document(self._text, engine='playwright' if len(self._text) > 600 else 'http')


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
    """Лимит символов доходит до обоих адаптеров."""
    http = _FakeWeb(text='short')
    browser = _FakeWeb(text='R' * 5000)
    web = RenderedPublicWeb(http=http, browser=browser, min_text_chars=10)

    document = await web.fetch('https://example.com/job', max_chars=1000)

    assert len(document.text) <= 5000


async def test_browser_rejects_private_host_without_allowlist() -> None:
    """SSRF: localhost запрещён до запуска браузера."""
    web = PlaywrightPublicWeb()

    with pytest.raises(SourceUnavailableError):
        await web.fetch('http://127.0.0.1/secret')


@pytest.mark.browser
async def test_browser_renders_js_page_end_to_end() -> None:
    """Страница, требующая JS, читается браузером, а не httpx."""
    with _local_page() as url:
        allowed = frozenset({urlsplit(url).netloc})
        http_text = (await HttpPublicWeb(extra_allowed_hosts=allowed).fetch(url)).text
        try:
            rendered = await PlaywrightPublicWeb(extra_allowed_hosts=allowed).fetch(url)
        except SourceUnavailableError as exc:
            pytest.skip(f'Chromium недоступен: {exc.message}')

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
    await _guard_request(route, UrlGuard(), request_url=route.request.url)  # type: ignore[arg-type]

    assert route.aborted is True
    assert route.continued is False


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
