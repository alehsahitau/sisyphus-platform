"""Общий дедлайн HTTP-fetch и граница кэша DNS-проверок."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest

from src.application.errors import SourceUnavailableError
from src.infrastructure.http import url_guard as url_guard_module
from src.infrastructure.http.public_web import HttpPublicWeb
from src.infrastructure.http.url_guard import UrlGuard

if TYPE_CHECKING:
    from collections.abc import Iterator

#: Сколько секунд обработчик «зависает» после первого байта тела.
_SLOW_HOLD_SEC = 1.0


class _SlowHandler(BaseHTTPRequestHandler):
    """Отдаёт заголовки и первый байт, затем надолго замолкает."""

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', '1000')
        self.end_headers()
        self.wfile.write(b'a')
        self.wfile.flush()
        time.sleep(_SLOW_HOLD_SEC)
        try:
            self.wfile.write(b'b' * 999)
        except OSError:
            return

    def log_message(self, *args: object) -> None:
        del args


class _ThreadingServer(ThreadingHTTPServer):
    """Не держать тестовый процесс из-за медленного обработчика."""

    daemon_threads = True


@contextmanager
def _slow_page() -> Iterator[str]:
    """Поднять локальный медленный сервер и вернуть URL."""
    server = _ThreadingServer(('127.0.0.1', 0), _SlowHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_address[1]}/slow'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


async def test_fetch_is_bounded_by_total_deadline() -> None:
    """Медленный источник обрывается общим дедлайном, а не отдельным таймаутом запроса."""
    with _slow_page() as url:
        allowed = frozenset({urlsplit(url).netloc})
        web = HttpPublicWeb(extra_allowed_hosts=allowed, timeout_sec=5.0, total_timeout_sec=0.2)
        started = time.monotonic()
        with pytest.raises(SourceUnavailableError):
            await web.fetch(url)
        elapsed = time.monotonic() - started

    assert elapsed < _SLOW_HOLD_SEC


async def test_verified_dns_cache_has_size_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """Кэш успешных DNS-проверок не растёт без границы на долгоживущем объекте."""
    monkeypatch.setattr(url_guard_module, '_VERIFIED_MAX_ENTRIES', 2)

    def _fake_getaddrinfo(host: str, port: object, **kwargs: object) -> list[tuple[object, ...]]:
        del host, port, kwargs
        return [(2, 1, 6, '', ('93.184.216.34', 0))]

    monkeypatch.setattr(url_guard_module.socket, 'getaddrinfo', _fake_getaddrinfo)
    guard = UrlGuard()

    for host in ('a.example.com', 'b.example.com', 'c.example.com'):
        await guard.ensure_public_host(f'https://{host}/page')

    assert len(guard._verified) <= 2
    assert 'a.example.com' not in guard._verified
