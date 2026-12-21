"""SSRF-гард для недоверенного внешнего чтения (HTTP и браузер).

Один набор правил на оба транспорта: схема, порт, логин в URL, запрет
localhost/private/link-local/metadata, проверка DNS-резолва.

`extra_allowed_hosts` существует только для локальных тестов и разработки: в
production он пуст. Исключение задаётся как `host` или `host:port` — второй вид
нужен, чтобы тестовый сервер на случайном порту не расширял правило для всего хоста.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, urlsplit

from src.application.errors import SourceUnavailableError
from src.domain.net_policy import is_forbidden_host, is_forbidden_ip, parse_host_ip
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ['UrlGuard', 'html_to_text']

_log = get_logger(__name__)

#: Разрешённые порты: только веб.
_ALLOWED_PORTS = frozenset({None, 80, 443})

#: Сколько секунд доверять успешному DNS-ответу. Ноль означал бы резолв на
#: каждый субресурс; бессрочный кэш расширял бы TOCTOU-окно до жизни объекта.
_VERIFIED_TTL_SEC = 30.0

#: Верхняя граница числа хостов в кэше: TTL сам по себе не удерживает размер
#: словаря на долгоживущем экземпляре.
_VERIFIED_MAX_ENTRIES = 1024


class _TextExtractor(HTMLParser):
    """Достать текст из HTML без script/style."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag in {'script', 'style', 'noscript'}:
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {'script', 'style', 'noscript'} and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip and data.strip():
            self.parts.append(data.strip())


def html_to_text(raw: str) -> str:
    """HTML → plain text без script/style."""
    parser = _TextExtractor()
    parser.feed(raw)
    return ' '.join('\n'.join(parser.parts).split())


class UrlGuard:
    """Проверки URL перед сетевым доступом и на каждом шаге redirect/субресурса."""

    def __init__(self, *, extra_allowed_hosts: frozenset[str] = frozenset()) -> None:
        """Зафиксировать исключения (только для тестов и локальной разработки)."""
        self._extra = frozenset(host.strip().casefold() for host in extra_allowed_hosts if host.strip())
        self._verified: dict[str, float] = {}
        self._monotonic = time.monotonic

    def validate(self, url: str) -> str:
        """Проверить URL и вернуть нормализованный вид без fragment.

        Raises:
            SourceUnavailableError: Если схема, порт, логин или хост запрещены.
        """
        parts = urlsplit(url.strip())
        host = (parts.hostname or '').rstrip('.').casefold()
        if parts.scheme not in {'http', 'https'}:
            _log.warning('SSRF-гард отклонил URL', extra={'reason': 'scheme', 'host': host or None})
            raise SourceUnavailableError('Разрешены только http/https URL.')
        if not parts.hostname:
            _log.warning('SSRF-гард отклонил URL', extra={'reason': 'no_host'})
            raise SourceUnavailableError('URL без хоста.')
        if parts.username or parts.password:
            _log.warning(
                'SSRF-гард отклонил URL с учётными данными',
                extra={'reason': 'credentials', 'host': host, 'has_password': bool(parts.password)},
            )
            raise SourceUnavailableError('URL с логином/паролем запрещён.')
        try:
            port = parts.port
        except ValueError as exc:
            _log.warning('SSRF-гард отклонил URL', extra={'reason': 'bad_port', 'host': host})
            raise SourceUnavailableError('Некорректный порт URL.') from exc
        if self._is_exempt(parts, host):
            _log.debug('SSRF-гард: хост освобождён явным исключением', extra={'host': host})
            return parts._replace(fragment='').geturl()
        if port not in _ALLOWED_PORTS:
            _log.warning('SSRF-гард отклонил URL', extra={'reason': 'port', 'host': host, 'port': port})
            raise SourceUnavailableError('Разрешены только порты 80/443.')
        if is_forbidden_host(host):
            _log.warning('SSRF-гард отклонил внутренний адрес', extra={'reason': 'forbidden_host', 'host': host})
            raise SourceUnavailableError('Локальные и внутренние адреса запрещены.')
        self._check_literal_address(host)
        return parts._replace(fragment='').geturl()

    def _is_exempt(self, parts: SplitResult, host: str) -> bool:
        """Проверить исключение по `host` или `host:port`."""
        if host in self._extra:
            return True
        return bool(parts.port) and f'{host}:{parts.port}' in self._extra

    @staticmethod
    def _check_literal_address(host: str) -> None:
        """Запретить приватный/loopback IP, заданный литералом."""
        parsed = parse_host_ip(host)
        if parsed is None:
            return
        if is_forbidden_ip(parsed):
            _log.warning('SSRF-гард отклонил приватный IP', extra={'reason': 'private_ip', 'host': host})
            raise SourceUnavailableError('Приватные, loopback и link-local адреса запрещены.')

    async def ensure_public_host(self, url: str) -> None:
        """Разрешить хост и проверить все IP на публичность (кэш с TTL).

        DNS-rebinding остаётся остаточным риском: проверка и соединение не атомарны.
        TTL ограничивает окно, но не заменяет сетевую изоляцию.

        Raises:
            SourceUnavailableError: Если хост не резолвится или указывает внутрь.
        """
        host = self._host_to_resolve(url)
        if host is None:
            return
        now = self._monotonic()
        if self._cached(host, now):
            return
        try:
            # `to_thread` не отменяется: общий дедлайн прекращает ожидание, но уже
            # запущенный `getaddrinfo` дорабатывает в фоне и результат не используется.
            infos: Iterable[tuple[int, int, int, str, tuple[object, ...]]] = await asyncio.to_thread(
                socket.getaddrinfo,
                host,
                None,
                type=socket.SOCK_STREAM,
            )
        except OSError as exc:
            _log.warning(
                'SSRF-гард: хост не разрешился',
                extra={'reason': 'dns_error', 'host': host, 'error_type': type(exc).__name__},
            )
            raise SourceUnavailableError('Не удалось разрешить хост URL.') from exc
        self._verify_infos(host, infos)
        self._remember(host, now)

    def ensure_public_host_sync(self, url: str) -> None:
        """Синхронная DNS-проверка для sync-точек сборки модели.

        Блокирует поток на системный DNS-таймаут, поэтому применяется только
        там, где async-контракт недоступен; для probe и внешнего чтения есть
        `ensure_public_host`.

        Raises:
            SourceUnavailableError: Если хост не резолвится или указывает внутрь.
        """
        host = self._host_to_resolve(url)
        if host is None:
            return
        now = self._monotonic()
        if self._cached(host, now):
            return
        try:
            infos: Iterable[tuple[int, int, int, str, tuple[object, ...]]] = socket.getaddrinfo(
                host, None, type=socket.SOCK_STREAM
            )
        except OSError as exc:
            _log.warning(
                'SSRF-гард: хост не разрешился',
                extra={'reason': 'dns_error', 'host': host, 'error_type': type(exc).__name__},
            )
            raise SourceUnavailableError('Не удалось разрешить хост URL.') from exc
        self._verify_infos(host, infos)
        self._remember(host, now)

    def _host_to_resolve(self, url: str) -> str | None:
        """Вернуть нормализованный хост, если его резолв нужно проверить."""
        parts = urlsplit(url)
        host = (parts.hostname or '').rstrip('.').casefold()
        if not host or self._is_exempt(parts, host):
            return None
        return host

    def _cached(self, host: str, now: float) -> bool:
        """Есть ли свежий положительный результат резолва."""
        checked_at = self._verified.get(host)
        return checked_at is not None and now - checked_at < _VERIFIED_TTL_SEC

    @staticmethod
    def _verify_infos(host: str, infos: Iterable[tuple[int, int, int, str, tuple[object, ...]]]) -> None:
        """Проверить все адреса DNS-ответа на публичность."""
        addresses = {str(info[4][0]) for info in infos}
        if not addresses:
            _log.warning('SSRF-гард: хост не разрешился', extra={'reason': 'dns_empty', 'host': host})
            raise SourceUnavailableError('Хост URL не разрешился.')
        for address in addresses:
            try:
                parsed = ipaddress.ip_address(address)
            except ValueError as exc:
                _log.warning('SSRF-гард: некорректный IP', extra={'reason': 'bad_ip', 'host': host})
                raise SourceUnavailableError('Некорректный IP-адрес хоста.') from exc
            if is_forbidden_ip(parsed):
                _log.warning(
                    'SSRF-гард отклонил приватный адрес хоста',
                    extra={'reason': 'private_ip', 'host': host},
                )
                raise SourceUnavailableError('Приватные, loopback и link-local адреса запрещены.')

    def _remember(self, host: str, now: float) -> None:
        """Запомнить успешную проверку хоста, не давая кэшу расти без границы."""
        if len(self._verified) >= _VERIFIED_MAX_ENTRIES:
            for stale in [
                cached for cached, checked_at in self._verified.items() if now - checked_at >= _VERIFIED_TTL_SEC
            ]:
                del self._verified[stale]
            if len(self._verified) >= _VERIFIED_MAX_ENTRIES:
                self._verified.clear()
        self._verified[host] = now
