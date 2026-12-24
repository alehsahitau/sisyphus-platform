"""HttpPublicWeb: charset, MIME, User-Agent, trust_env и общие настройки HttpConfig."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import Headers

from src.application.errors import SourceUnavailableError
from src.bootstrap.factories.web_access import build_public_web
from src.infrastructure.http import public_web as module
from src.infrastructure.http.public_web import HttpPublicWeb
from src.infrastructure.http.settings import (
    PUBLIC_WEB_MAX_BYTES,
    PUBLIC_WEB_USER_AGENT,
    BrowserSection,
    HttpConfig,
)


class _FakeResponse:
    """Минимальный потоковый ответ httpx для проверки публичного чтения."""

    def __init__(self, body: bytes, *, content_type: str, status: int = 200) -> None:
        self.status_code = status
        self.headers = Headers({'content-type': content_type})
        self._body = body

    async def aiter_bytes(self):
        yield self._body


class _FakeStream:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeResponse:
        return self._response

    async def __aexit__(self, *args: object) -> None:
        del args


def _install_client(monkeypatch: pytest.MonkeyPatch, response: _FakeResponse) -> dict[str, Any]:
    """Подменить guarded-фабрику, запомнив аргументы и вызовы."""
    captured: dict[str, Any] = {}

    class _FakeClient:
        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            del args

        def stream(self, method: str, url: str) -> _FakeStream:
            captured['method'] = method
            captured['url'] = url
            return _FakeStream(response)

    def _guarded_factory(**kwargs: Any) -> _FakeClient:
        captured.update(kwargs)
        captured['guarded'] = True
        return _FakeClient()

    monkeypatch.setattr(module, 'create_guarded_async_client', _guarded_factory)
    return captured


async def test_public_web_decodes_windows_1251_from_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """Кодировка из `Content-Type` применяется к телу ответа."""
    body = 'Привет из документа'.encode('cp1251')
    captured = _install_client(
        monkeypatch,
        _FakeResponse(body, content_type='text/plain; charset=windows-1251'),
    )
    web = HttpPublicWeb(extra_allowed_hosts=frozenset({'example.com'}))

    document = await web.fetch('https://example.com/page')

    assert document.text == 'Привет из документа'
    assert captured['headers']['User-Agent'] == PUBLIC_WEB_USER_AGENT
    assert captured['timeout'] == 10.0
    assert captured['guarded'] is True


async def test_public_web_decodes_windows_1251_from_html_meta(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без charset в заголовке кодировка берётся из `<meta>` HTML-документа."""
    html = '<html><head><meta charset="windows-1251"></head><body><p>Привет</p></body></html>'
    _install_client(monkeypatch, _FakeResponse(html.encode('cp1251'), content_type='text/html'))
    web = HttpPublicWeb(extra_allowed_hosts=frozenset({'example.com'}))

    document = await web.fetch('https://example.com/page')

    assert 'Привет' in document.text


def test_public_web_decode_fallback_ignores_invalid_charset() -> None:
    """Неизвестный charset в заголовке не роняет разбор: осмысленный UTF-8 fallback."""
    assert module._decode_body(b'ok', content_type='text/plain; charset=unknown-charset', mime='text/plain') == 'ok'


async def test_public_web_rejects_unsupported_mime(monkeypatch: pytest.MonkeyPatch) -> None:
    """MIME вне общего allowlist отклоняется до декодирования."""
    _install_client(monkeypatch, _FakeResponse(b'%PDF-1.4', content_type='application/pdf'))
    web = HttpPublicWeb(extra_allowed_hosts=frozenset({'example.com'}))

    with pytest.raises(SourceUnavailableError, match='MIME'):
        await web.fetch('https://example.com/file')


async def test_public_web_uses_configured_limits_and_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Лимит байт, MIME и User-Agent приходят из HttpConfig через фабрику."""
    captured = _install_client(monkeypatch, _FakeResponse(b'ok', content_type='text/plain'))
    config = HttpConfig(
        timeout=3.5,
        max_response_bytes=2048,
        user_agent='CustomBot/2.0',
        allowed_mime_types=frozenset({'text/plain'}),
        browser=BrowserSection(render_js=False),
    )
    web = build_public_web(config=config)

    await web.fetch('https://example.com/page')

    assert isinstance(web, HttpPublicWeb)
    assert captured['headers']['User-Agent'] == 'CustomBot/2.0'
    assert captured['timeout'] == 3.5
    assert web._max_bytes == 2048
    assert web._allowed_mime_types == frozenset({'text/plain'})
    assert PUBLIC_WEB_MAX_BYTES > 2048
