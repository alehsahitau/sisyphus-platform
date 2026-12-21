"""Общий дедлайн HTTP-fetch и граница кэша DNS-проверок."""

from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest

from src.application.errors import SourceUnavailableError
from src.infrastructure.http import url_guard as url_guard_module
from src.infrastructure.http.public_web import HttpPublicWeb
from src.infrastructure.http.url_guard import UrlGuard

if TYPE_CHECKING:
    from collections.abc import Generator

#: Страховочный срок ожидания обработчика: тест не должен висеть при регрессии.
_HOLD_TIMEOUT_SEC = 5.0


class _SlowHandler(BaseHTTPRequestHandler):
    """Отдаёт заголовки и первый байт, затем ждёт явного разрешения."""

    def __init__(self, *args: object, hold: _Hold, **kwargs: object) -> None:
        self._hold = hold
        super().__init__(*args, **kwargs)  # ty: ignore[invalid-argument-type]  # тестовый HTTP-обработчик с подменённым конструктором

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', '1000')
        self.end_headers()
        self.wfile.write(b'a')
        self.wfile.flush()
        self._hold.first_byte_sent.set()
        self._hold.release.wait(timeout=_HOLD_TIMEOUT_SEC)
        try:
            self.wfile.write(b'b' * 999)
            self.wfile.flush()
            self._hold.body_sent.set()
        except OSError:
            return

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - сигнатура BaseHTTPRequestHandler
        del format, args


class _Hold:
    """Управляемые события медленного обработчика без sleep-ожиданий."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.first_byte_sent = threading.Event()
        self.body_sent = threading.Event()


class _ThreadingServer(ThreadingHTTPServer):
    """Не держать тестовый процесс из-за медленного обработчика."""

    daemon_threads = True


@contextmanager
def _held_page() -> Generator[tuple[str, _Hold]]:
    """Поднять локальный сервер, тело ответа которого закрывается вручную."""
    hold = _Hold()
    server = _ThreadingServer(('127.0.0.1', 0), partial(_SlowHandler, hold=hold))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_address[1]}/slow', hold
    finally:
        hold.release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


async def test_fetch_is_bounded_by_total_deadline() -> None:
    """Медленный источник обрывается общим дедлайном, не дожидаясь конца тела."""
    with _held_page() as (url, hold):
        allowed = frozenset({urlsplit(url).netloc})
        web = HttpPublicWeb(extra_allowed_hosts=allowed, timeout_sec=5.0, total_timeout_sec=1.0)
        completed_before_release = False
        try:
            with pytest.raises(SourceUnavailableError):
                await asyncio.wait_for(web.fetch(url), timeout=3.0)
            completed_before_release = not hold.body_sent.is_set()
        finally:
            hold.release.set()

    assert hold.first_byte_sent.is_set()
    assert completed_before_release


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
