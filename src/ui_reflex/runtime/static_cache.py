"""Политика HTTP-кэширования статики и служебных маршрутов Reflex.

Reflex отдаёт файлы без `Cache-Control`: Starlette ставит только `ETag` и
`Last-Modified`, а `PrecompressedStaticFiles` добавляет `Vary`/`Content-Encoding`.
Без явной политики браузер каждый раз условно перезапрашивает ассеты, а прокси и
CDN вольны угадывать срок жизни. Здесь политика задаётся по пути и статусу:
контент-хешированные ассеты неизменяемы, HTML обязан ревалидироваться (иначе
старая страница ссылается на удалённые чанки и даёт белый экран), а PII и
capability-ссылки не кэшируются вовсе.

Middleware не читает тело ответа: решение принимается на `http.response.start`.
Уже установленный `Cache-Control` не перезаписывается, чтобы политика
внутреннего обработчика оставалась сильнее общей.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ['StaticCacheMiddleware']

#: Контент-хешированный ассет: имя чанка несёт 8-символьный хеш содержимого,
#: поэтому новый файл получает новый URL и старый ответ не устаревает.
_HASHED_ASSET = re.compile(r'^/assets/[^/]+-[A-Za-z0-9_-]{8}\.(?:js|css|woff2)$')

_GET_HEAD = frozenset({'GET', 'HEAD'})
#: Статусы, для которых действует положительная политика кэша (304 — ревалидация).
_CACHEABLE_STATUSES = frozenset({200, 304})
_HTTP_NOT_FOUND = 404

_IMMUTABLE = 'public, max-age=31536000, immutable'
_REVALIDATE = 'public, max-age=0, must-revalidate'
#: Иконки меняются редко, но не хешируются в имени: часовой кэш ограничивает
#: перезапрос при этом не закрепляет устаревший файл на год.
_ICON_CACHE = 'public, max-age=3600'
_NO_STORE = 'no-store'
_PRIVATE_NO_STORE = 'private, no-store'

#: Префиксы, не отдающие HTML и не являющиеся корневыми файлами; `/_reflex` и
#: его подпути — служебные маршруты backend (`/session`, `/cookies/sync`).
_NON_PAGE_PREFIXES = (
    '/assets',
    '/auth/',
    '/share/',
    '/_upload/',
    '/_event',
    '/_reflex',
    '/_reflex/',
    '/socket.io',
)


class StaticCacheMiddleware:
    """Проставлять `Cache-Control` по пути, методу и статусу ответа."""

    def __init__(self, app: ASGIApp) -> None:
        """Сохранить оборачиваемое приложение."""
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Обернуть `send` и добавить заголовок к началу HTTP-ответа."""
        if scope['type'] != 'http':
            # WebSocket и lifespan не имеют HTTP-заголовков ответа.
            await self._app(scope, receive, send)
            return
        path = str(scope.get('path', '') or '')
        method = str(scope.get('method', 'GET') or 'GET').upper()

        async def send_with_policy(message: Message) -> None:
            if message['type'] == 'http.response.start':
                _apply_cache_control(message, path=path, method=method)
            await send(message)

        await self._app(scope, receive, send_with_policy)


def _apply_cache_control(message: Message, *, path: str, method: str) -> None:
    """Добавить `Cache-Control`, если политика нашлась и заголовка ещё нет."""
    headers: list[tuple[bytes, bytes]] = list(message.get('headers') or [])
    if any(name.lower() == b'cache-control' for name, _ in headers):
        return
    value = _cache_control_for(path, method=method, status=int(message.get('status', 0)))
    if value is None:
        return
    headers.append((b'cache-control', value.encode('latin-1')))
    message['headers'] = headers


def _cache_control_for(path: str, *, method: str, status: int) -> str | None:
    """Выбрать политику: запрет кэша важнее срока, метод — раньше статуса."""
    if _is_private(path):
        return _PRIVATE_NO_STORE
    if _is_no_store(path):
        return _NO_STORE
    if method not in _GET_HEAD:
        return None
    if path == '/assets' or path.startswith('/assets/'):
        return _asset_cache_control(path, status)
    if status not in _CACHEABLE_STATUSES:
        return None
    return _public_path_cache_control(path)


def _asset_cache_control(path: str, status: int) -> str | None:
    """Хешированный ассет — immutable; отсутствующий ассет не должен кэшироваться."""
    if status == _HTTP_NOT_FOUND:
        # Негативный ответ прокси иначе закрепил бы ссылку на удалённый чанк.
        return _NO_STORE
    if status in _CACHEABLE_STATUSES and _HASHED_ASSET.fullmatch(path):
        return _IMMUTABLE
    return None


def _public_path_cache_control(path: str) -> str | None:
    """Публичные страницы и корневые файлы: ревалидация, иконки — час."""
    if _is_icon(path):
        return _ICON_CACHE
    if _is_root_file(path) or _is_page(path):
        return _REVALIDATE
    return None


def _is_private(path: str) -> bool:
    """Capability-ссылка и пользовательская загрузка не кэшируются нигде."""
    return path in {'/share', '/_upload'} or path.startswith(('/share/', '/_upload/'))


def _is_no_store(path: str) -> bool:
    """Сессия, health-пробы, polling-канал и обмен сессией Reflex не кэшируются.

    `/_reflex/session` — JSON `POST`, который браузер шлёт для получения
    сессионной cookie; `/_reflex/` покрывает и этот путь, и служебные подпути,
    которые иначе получили бы HTML-политику.
    """
    return path in {'/auth', '/healthz', '/readyz', '/_event', '/_reflex'} or path.startswith(
        ('/auth/', '/_event/', '/_reflex/')
    )


def _is_icon(path: str) -> bool:
    """Иконки установки и apple-touch: имя не хешируется, срок ограничен часом."""
    name = path.removeprefix('/')
    return name == 'apple-touch-icon.png' or (name.startswith('icon-') and name.endswith('.png'))


def _is_root_file(path: str) -> bool:
    """Файл из `public/`: один сегмент пути с расширением (`/manifest.json`)."""
    return path.count('/') == 1 and '.' in path.removeprefix('/')


def _is_page(path: str) -> bool:
    """HTML-маршрут: без расширения и вне служебных префиксов.

    Catch-all отдаёт ту же страницу workspace, поэтому неизвестный путь без
    расширения тоже HTML и подчиняется ревалидации.
    """
    return not path.startswith(_NON_PAGE_PREFIXES) and '.' not in path.rpartition('/')[2]
