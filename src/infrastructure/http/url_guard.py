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
from src.domain.net_policy import (
    is_always_forbidden_ip,
    is_forbidden_host,
    is_forbidden_ip,
    is_forbidden_target,
    parse_host_ip,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ['UrlGuard', 'html_to_text']

type _AddrInfo = tuple[int, int, int, str, tuple[object, ...]]

_log = get_logger(__name__)

#: Разрешённые порты: только веб.
_ALLOWED_PORTS = frozenset({None, 80, 443})

#: Сколько секунд доверять успешному DNS-ответу. Ноль означал бы резолв на
#: каждый субресурс; бессрочный кэш расширял бы TOCTOU-окно до жизни объекта.
_VERIFIED_TTL_SEC = 30.0

#: Верхняя граница числа хостов в кэше: TTL сам по себе не удерживает размер
#: словаря на долгоживущем экземпляре.
_VERIFIED_MAX_ENTRIES = 1024

#: Единый текст отказа по внутреннему/служебному адресу.
_FORBIDDEN_ADDRESS_MESSAGE = 'Приватные, loopback и link-local адреса запрещены.'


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
        self._addresses: dict[str, tuple[str, ...]] = {}
        self._exempt_verified: dict[str, float] = {}
        self._exempt_addresses: dict[str, tuple[str, ...]] = {}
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
            raise SourceUnavailableError(_FORBIDDEN_ADDRESS_MESSAGE)

    async def resolve_public_hosts(self, url: str) -> tuple[str, ...]:
        """Вернуть IP-адреса хоста для закрепления соединения за проверенным DNS.

        Для обычного хоста проверяются все адреса ответа: любой приватный
        адрес отклоняет резолв целиком. Явное исключение `extra_allowed_hosts`
        разрешает локальный адрес без публичной проверки. Результат кэшируется
        на TTL, адреса идут в порядке DNS-ответа без дублей.

        Raises:
            SourceUnavailableError: Если URL запрещён, хост не резолвится или
                среди адресов есть приватный/служебный.
        """
        parts, host = self._validated_parts(url)
        if self._is_exempt(parts, host):
            literal = parse_host_ip(host)
            if literal is not None:
                return (str(literal),)
            return await self._resolve_host(host, require_public=False)
        return await self._resolve_host(host, require_public=True)

    async def ensure_public_host(self, url: str) -> None:
        """Разрешить хост и проверить все IP на публичность (кэш с TTL).

        Адреса для закрепления соединения возвращает `resolve_public_hosts`;
        сам `ensure_public_host` их не удерживает, поэтому для клиентов без
        pinning'а DNS-rebinding остаётся остаточным риском.

        Raises:
            SourceUnavailableError: Если хост не резолвится или указывает внутрь.
        """
        parts, host = self._parts_for_resolution(url)
        if not host:
            return
        if self._is_exempt(parts, host):
            return
        await self._resolve_host(host, require_public=True)

    def ensure_public_host_sync(self, url: str) -> None:
        """Синхронная DNS-проверка для sync-точек сборки модели.

        Блокирует поток на системный DNS-таймаут, поэтому применяется только
        там, где async-контракт недоступен; для probe и внешнего чтения есть
        `ensure_public_host`.

        Raises:
            SourceUnavailableError: Если хост не резолвится или указывает внутрь.
        """
        parts, host = self._parts_for_resolution(url)
        if not host or self._is_exempt(parts, host):
            return
        self._resolve_host_sync(host, require_public=True)

    async def ensure_provider_host(self, url: str, *, allow_private: bool) -> None:
        """Проверить хост пользовательского провайдера по сетевой политике.

        Для `allow_private=True` private/loopback разрешены, но metadata и
        link-local адреса отклоняются и по DNS, чтобы флаг не открывал их
        через доменное имя.

        Raises:
            SourceUnavailableError: Если хост не резолвится или запрещён.
        """
        _, host = self._parts_for_resolution(url)
        self._ensure_provider_host_static(host, allow_private=allow_private)
        if parse_host_ip(host) is not None:
            return
        if host:
            await self._resolve_host(host, require_public=not allow_private)

    def ensure_provider_host_sync(self, url: str, *, allow_private: bool) -> None:
        """Синхронная DNS-проверка пользовательского провайдера.

        Raises:
            SourceUnavailableError: Если хост не резолвится или запрещён.
        """
        _, host = self._parts_for_resolution(url)
        self._ensure_provider_host_static(host, allow_private=allow_private)
        if parse_host_ip(host) is not None or not host:
            return
        self._resolve_host_sync(host, require_public=not allow_private)

    def _ensure_provider_host_static(self, host: str, *, allow_private: bool) -> None:
        """Отклонить запрещённый хост/литерал до DNS-резолва."""
        if not host:
            _log.warning('SSRF-гард отклонил URL без хоста', extra={'reason': 'no_host'})
            raise SourceUnavailableError('URL без хоста.')
        if is_forbidden_target(host, allow_private=allow_private):
            _log.warning(
                'SSRF-гард отклонил внутренний адрес провайдера',
                extra={'reason': 'forbidden_host', 'host': host},
            )
            raise SourceUnavailableError(_FORBIDDEN_ADDRESS_MESSAGE)

    def _validated_parts(self, url: str) -> tuple[SplitResult, str]:
        """Проверить статические правила URL и вернуть его части с хостом."""
        normalized = self.validate(url)
        parts, host = self._parts_for_resolution(normalized)
        if not host:
            _log.warning('SSRF-гард отклонил URL без хоста', extra={'reason': 'no_host'})
            raise SourceUnavailableError('URL без хоста.')
        return parts, host

    @staticmethod
    def _parts_for_resolution(url: str) -> tuple[SplitResult, str]:
        """Разобрать хост для DNS-проверки без дополнительной статической валидации."""
        parts = urlsplit(url)
        return parts, (parts.hostname or '').rstrip('.').casefold()

    async def _resolve_host(self, host: str, *, require_public: bool) -> tuple[str, ...]:
        """Разрешить хост с TTL-кэшем и вернуть проверенные адреса."""
        now = self._monotonic()
        cached = self._cached_addresses(host, now, require_public=require_public)
        if cached is not None:
            return cached
        try:
            # `to_thread` не отменяется: общий дедлайн прекращает ожидание, но уже
            # запущенный `getaddrinfo` дорабатывает в фоне и результат не используется.
            infos: Iterable[_AddrInfo] = await asyncio.to_thread(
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
        addresses = self._verify_infos(host, infos, require_public=require_public)
        self._remember(host, now, addresses, require_public=require_public)
        return addresses

    def _resolve_host_sync(self, host: str, *, require_public: bool) -> tuple[str, ...]:
        """Синхронный вариант `_resolve_host` для сборки модели."""
        now = self._monotonic()
        cached = self._cached_addresses(host, now, require_public=require_public)
        if cached is not None:
            return cached
        try:
            infos: Iterable[_AddrInfo] = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            _log.warning(
                'SSRF-гард: хост не разрешился',
                extra={'reason': 'dns_error', 'host': host, 'error_type': type(exc).__name__},
            )
            raise SourceUnavailableError('Не удалось разрешить хост URL.') from exc
        addresses = self._verify_infos(host, infos, require_public=require_public)
        self._remember(host, now, addresses, require_public=require_public)
        return addresses

    def _cache_maps(
        self,
        *,
        require_public: bool,
    ) -> tuple[dict[str, float], dict[str, tuple[str, ...]]]:
        """Выбрать кэш по режиму: exempt-адреса не смешиваются с публичными."""
        if require_public:
            return self._verified, self._addresses
        return self._exempt_verified, self._exempt_addresses

    def _cached_addresses(
        self,
        host: str,
        now: float,
        *,
        require_public: bool,
    ) -> tuple[str, ...] | None:
        """Вернуть свежий закэшированный набор адресов хоста в том же режиме."""
        verified, addresses = self._cache_maps(require_public=require_public)
        checked_at = verified.get(host)
        if checked_at is None or now - checked_at >= _VERIFIED_TTL_SEC:
            return None
        return addresses.get(host)

    @staticmethod
    def _verify_infos(
        host: str,
        infos: Iterable[_AddrInfo],
        *,
        require_public: bool = True,
    ) -> tuple[str, ...]:
        """Проверить адреса DNS-ответа и вернуть нормализованные уникальные IP."""
        addresses: list[str] = []
        seen: set[str] = set()
        for info in infos:
            raw = str(info[4][0])
            try:
                parsed = ipaddress.ip_address(raw)
            except ValueError as exc:
                _log.warning('SSRF-гард: некорректный IP', extra={'reason': 'bad_ip', 'host': host})
                raise SourceUnavailableError('Некорректный IP-адрес хоста.') from exc
            if is_always_forbidden_ip(parsed) or (require_public and is_forbidden_ip(parsed)):
                _log.warning(
                    'SSRF-гард отклонил приватный адрес хоста',
                    extra={'reason': 'private_ip', 'host': host},
                )
                raise SourceUnavailableError(_FORBIDDEN_ADDRESS_MESSAGE)
            normalized = str(parsed)
            if normalized not in seen:
                seen.add(normalized)
                addresses.append(normalized)
        if not addresses:
            _log.warning('SSRF-гард: хост не разрешился', extra={'reason': 'dns_empty', 'host': host})
            raise SourceUnavailableError('Хост URL не разрешился.')
        return tuple(addresses)

    def _remember(
        self,
        host: str,
        now: float,
        addresses: tuple[str, ...],
        *,
        require_public: bool,
    ) -> None:
        """Запомнить успешную проверку хоста в кэше своего режима, не давая ему расти."""
        verified, cached_addresses = self._cache_maps(require_public=require_public)
        if len(verified) >= _VERIFIED_MAX_ENTRIES:
            for stale in [cached for cached, checked_at in verified.items() if now - checked_at >= _VERIFIED_TTL_SEC]:
                del verified[stale]
                cached_addresses.pop(stale, None)
            if len(verified) >= _VERIFIED_MAX_ENTRIES:
                verified.clear()
                cached_addresses.clear()
        verified[host] = now
        cached_addresses[host] = addresses
