# mypy: disable-error-code="arg-type,unused-ignore"
"""Политика `Cache-Control` для статики и служебных маршрутов."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.ui_reflex.runtime.static_cache import StaticCacheMiddleware

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


async def _run(
    path: str,
    *,
    method: str = 'GET',
    status: int = 200,
    scope_type: str = 'http',
    headers: list[tuple[bytes, bytes]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Прогнать запрос через middleware и вернуть сообщения и scope."""
    seen: dict[str, Any] | None = None

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        nonlocal seen
        del receive
        seen = scope
        if scope_type == 'websocket':
            await send({'type': 'websocket.accept', 'subprotocol': None})
            return
        await send({'type': 'http.response.start', 'status': status, 'headers': list(headers or [])})
        await send({'type': 'http.response.body', 'body': b'ok'})

    messages: list[dict[str, Any]] = []
    middleware = StaticCacheMiddleware(app)  # type: ignore[arg-type]
    scope = {'type': scope_type, 'path': path, 'method': method}
    await middleware(scope, _receive(), _send(messages))  # type: ignore[arg-type]
    return messages, seen


def _cache_control(messages: list[dict[str, Any]]) -> str | None:
    """Вернуть значение `Cache-Control` из начала ответа."""
    start = next(message for message in messages if message['type'] == 'http.response.start')
    for name, value in start['headers']:
        if name.lower() == b'cache-control':
            return str(value.decode())
    return None


async def _no_body() -> dict[str, Any]:
    return {'type': 'http.request', 'body': b'', 'more_body': False}


def _receive() -> Callable[[], Awaitable[dict[str, Any]]]:
    return _no_body


def _send(messages: list[dict[str, Any]]) -> Callable[[dict[str, Any]], Awaitable[None]]:
    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    return send


async def test_hashed_assets_are_immutable() -> None:
    """Контент-хешированный js/css/woff2 кэшируется на год."""
    for path in (
        '/assets/index-C1aVpbp_.js',
        '/assets/app-BE6wwD0W.css',
        '/assets/font-C1aVpbp_.woff2',
    ):
        messages, _ = await _run(path)

        assert _cache_control(messages) == 'public, max-age=31536000, immutable', path


async def test_asset_304_keeps_immutable_policy() -> None:
    """Условный ответ 304 сохраняет ту же политику, что и 200."""
    messages, _ = await _run('/assets/index-C1aVpbp_.js', status=304)

    assert _cache_control(messages) == 'public, max-age=31536000, immutable'


async def test_missing_asset_is_not_cached() -> None:
    """404 под `/assets` не закрепляет ссылку на удалённый чанк."""
    messages, _ = await _run('/assets/gone-C1aVpbp_.js', status=404)

    value = _cache_control(messages)
    assert value == 'no-store'
    assert 'immutable' not in value


async def test_html_routes_must_revalidate() -> None:
    """HTML обязан ревалидироваться, иначе страница сошлётся на старые чанки."""
    for path in ('/', '/today', '/docs', '/profile/settings', '/chat/conv-1', '/unknown/page'):
        messages, _ = await _run(path)

        assert _cache_control(messages) == 'public, max-age=0, must-revalidate', path


async def test_html_route_skips_policy_without_cacheable_status() -> None:
    """500 на странице не получает публичную политику."""
    messages, _ = await _run('/docs', status=500)

    assert _cache_control(messages) is None


async def test_share_and_upload_are_private_no_store() -> None:
    """Capability-ссылка и пользовательская загрузка не кэшируются нигде."""
    for path in ('/share/token-1', '/_upload/file'):
        messages, _ = await _run(path)

        assert _cache_control(messages) == 'private, no-store', path


async def test_service_routes_are_no_store() -> None:
    """Сессия, пробы и polling-канал не попадают в кэш."""
    for path in ('/auth/login', '/healthz', '/readyz', '/_event'):
        messages, _ = await _run(path, method='POST' if path == '/auth/login' else 'GET')

        assert _cache_control(messages) == 'no-store', path


async def test_reflex_service_routes_are_no_store() -> None:
    """Обмен сессией и служебные подпути `/_reflex/` не кэшируются как HTML.

    `/_reflex/session` — JSON `POST`, который браузер шлёт для получения
    сессионной cookie; ответ не должен попадать в кэш. `/_reflex/cookies/sync`
    — служебный подпуть, и раньше он получал HTML-политику `must-revalidate`,
    потому что префикс не был исключён из страниц.
    """
    for path, method in (('/_reflex/session', 'POST'), ('/_reflex/cookies/sync', 'GET')):
        messages, _ = await _run(path, method=method)

        assert _cache_control(messages) == 'no-store', path


async def test_root_files_must_revalidate_and_icons_are_cached() -> None:
    """Корневые файлы ревалидируются, иконки получают ограниченный час."""
    for path in ('/shortcuts.js', '/palette.js', '/motion.css', '/manifest.json', '/favicon.ico'):
        messages, _ = await _run(path)

        assert _cache_control(messages) == 'public, max-age=0, must-revalidate', path

    for path in ('/icon-192.png', '/icon-512.png', '/apple-touch-icon.png'):
        messages, _ = await _run(path)

        assert _cache_control(messages) == 'public, max-age=3600', path


async def test_existing_cache_control_is_not_overwritten() -> None:
    """Политика внутреннего обработчика сильнее общей."""
    messages, _ = await _run(
        '/assets/index-C1aVpbp_.js',
        headers=[(b'cache-control', b'private, max-age=5')],
    )

    start = next(message for message in messages if message['type'] == 'http.response.start')
    values = [value for name, value in start['headers'] if name.lower() == b'cache-control']
    assert values == [b'private, max-age=5']


async def test_non_read_method_on_page_gets_no_policy() -> None:
    """Страница по POST не является публичным HTML-ресурсом."""
    messages, _ = await _run('/docs', method='POST')

    assert _cache_control(messages) is None


async def test_websocket_scope_is_untouched() -> None:
    """WebSocket не имеет HTTP-заголовков: middleware не вмешивается."""
    messages, seen = await _run('/socket.io/', scope_type='websocket')

    assert seen is not None
    assert seen['type'] == 'websocket'
    assert messages == [{'type': 'websocket.accept', 'subprotocol': None}]
