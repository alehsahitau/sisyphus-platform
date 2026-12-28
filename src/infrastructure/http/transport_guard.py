"""Guarded-транспорты httpx/httpx2 для исходящих запросов к внешним API.

Транспорт проверяет каждый запрос заново: схему, хост и все адреса DNS-ответа
по сетевой политике. `allow_private` разрешает private/loopback (локальная
модель), но metadata и link-local отклоняются всегда. Такой запрос не проходит
после redirect или смены DNS между сборкой модели и вызовом; соединение после
проверки выполняет штатный транспорт, поэтому окно TOCTOU между проверкой DNS
и подключением остаётся.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
import httpx2

from src.domain.net_policy import is_forbidden_target, parse_host_ip

if TYPE_CHECKING:
    import ssl
    from collections.abc import Sequence

__all__ = [
    'GuardedHttpx2AsyncClient',
    'GuardedHttpx2AsyncTransport',
    'GuardedHttpx2Client',
    'GuardedHttpx2Transport',
    'GuardedHttpxAsyncTransport',
    'GuardedHttpxSyncTransport',
]

_BLOCKED_MESSAGE = 'Сетевой гард отклонил запрос к запрещённому адресу.'

#: Ссылки на задачи закрытия из `__del__`, чтобы loop не собрал их до выполнения.
_CLOSING_TASKS: set[asyncio.Task[None]] = set()


class _RequestBlockedError(Exception):
    """Внутренний сигнал транспорта: запрос не прошёл сетевую политику."""


def _parse_target(url: str) -> tuple[str, str, int]:
    """Разобрать URL запроса и вернуть схему, нормализованный хост и порт."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or '').strip().strip('[]').rstrip('.').casefold()
    if scheme not in {'http', 'https'} or not host or parts.username or parts.password:
        raise _RequestBlockedError(_BLOCKED_MESSAGE)
    try:
        port = parts.port or (443 if scheme == 'https' else 80)
    except ValueError as exc:
        raise _RequestBlockedError(_BLOCKED_MESSAGE) from exc
    return scheme, host, port


def _validate_addresses(
    host: str,
    infos: Sequence[Any],
    *,
    allow_private: bool,
) -> tuple[str, ...]:
    """Проверить все адреса DNS-ответа и вернуть уникальные IP в порядке ответа."""
    addresses: list[str] = []
    seen: set[str] = set()
    for info in infos:
        raw = str(info[4][0])
        try:
            parsed = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise _RequestBlockedError(_BLOCKED_MESSAGE) from exc
        if is_forbidden_target(str(parsed), allow_private=allow_private):
            raise _RequestBlockedError(_BLOCKED_MESSAGE)
        normalized = str(parsed)
        if normalized not in seen:
            seen.add(normalized)
            addresses.append(normalized)
    if not addresses:
        raise _RequestBlockedError(f'Хост {host!r} не разрешился.')
    return tuple(addresses)


def _resolve_sync(url: str, *, allow_private: bool) -> None:
    """Проверить URL запроса и его DNS-ответ синхронно."""
    _, host, port = _parse_target(url)
    if is_forbidden_target(host, allow_private=allow_private):
        raise _RequestBlockedError(_BLOCKED_MESSAGE)
    if parse_host_ip(host) is not None:
        return
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise _RequestBlockedError('Не удалось разрешить хост запроса.') from exc
    _validate_addresses(host, infos, allow_private=allow_private)


async def _resolve_async(url: str, *, allow_private: bool) -> None:
    """Проверить URL запроса и его DNS-ответ без блокировки event loop."""
    _, host, port = _parse_target(url)
    if is_forbidden_target(host, allow_private=allow_private):
        raise _RequestBlockedError(_BLOCKED_MESSAGE)
    if parse_host_ip(host) is not None:
        return
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo,
            host,
            port,
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise _RequestBlockedError('Не удалось разрешить хост запроса.') from exc
    _validate_addresses(host, infos, allow_private=allow_private)


def _inner_kwargs(
    *,
    verify: bool | str | ssl.SSLContext,
    limits: httpx.Limits | httpx2.Limits | None,
) -> dict[str, Any]:
    """Собрать аргументы штатного транспорта без proxy-env."""
    kwargs: dict[str, Any] = {'verify': verify, 'trust_env': False}
    if limits is not None:
        kwargs['limits'] = limits
    return kwargs


class GuardedHttpxSyncTransport(httpx.BaseTransport):
    """Синхронный guarded-транспорт для классического httpx (Ollama)."""

    def __init__(
        self,
        *,
        allow_private: bool = False,
        verify: bool | str | ssl.SSLContext = True,
        limits: httpx.Limits | None = None,
    ) -> None:
        """Создать транспорт с проверкой каждого запроса по сетевой политике."""
        self._allow_private = allow_private
        self._inner = httpx.HTTPTransport(**_inner_kwargs(verify=verify, limits=limits))

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Отклонить запрещённый адрес до сетевого запроса."""
        try:
            _resolve_sync(str(request.url), allow_private=self._allow_private)
        except _RequestBlockedError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        return self._inner.handle_request(request)

    def close(self) -> None:
        """Закрыть пул соединений."""
        self._inner.close()


class GuardedHttpxAsyncTransport(httpx.AsyncBaseTransport):
    """Асинхронный guarded-транспорт для классического httpx."""

    def __init__(
        self,
        *,
        allow_private: bool = False,
        verify: bool | str | ssl.SSLContext = True,
        limits: httpx.Limits | None = None,
    ) -> None:
        """Создать транспорт с проверкой каждого запроса по сетевой политике."""
        self._allow_private = allow_private
        self._inner = httpx.AsyncHTTPTransport(**_inner_kwargs(verify=verify, limits=limits))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Отклонить запрещённый адрес до сетевого запроса."""
        try:
            await _resolve_async(str(request.url), allow_private=self._allow_private)
        except _RequestBlockedError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        """Закрыть пул соединений."""
        await self._inner.aclose()


class GuardedHttpx2Transport(httpx2.BaseTransport):
    """Синхронный guarded-транспорт для httpx2 (SDK OpenAI/Anthropic)."""

    def __init__(
        self,
        *,
        allow_private: bool = False,
        verify: bool | str | ssl.SSLContext = True,
        limits: httpx2.Limits | None = None,
    ) -> None:
        """Создать транспорт с проверкой каждого запроса по сетевой политике."""
        self._allow_private = allow_private
        self._inner = httpx2.HTTPTransport(**_inner_kwargs(verify=verify, limits=limits))

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        """Отклонить запрещённый адрес до сетевого запроса."""
        try:
            _resolve_sync(str(request.url), allow_private=self._allow_private)
        except _RequestBlockedError as exc:
            raise httpx2.ConnectError(str(exc), request=request) from exc
        return self._inner.handle_request(request)

    def close(self) -> None:
        """Закрыть пул соединений."""
        self._inner.close()


class GuardedHttpx2AsyncTransport(httpx2.AsyncBaseTransport):
    """Асинхронный guarded-транспорт для httpx2."""

    def __init__(
        self,
        *,
        allow_private: bool = False,
        verify: bool | str | ssl.SSLContext = True,
        limits: httpx2.Limits | None = None,
    ) -> None:
        """Создать транспорт с проверкой каждого запроса по сетевой политике."""
        self._allow_private = allow_private
        self._inner = httpx2.AsyncHTTPTransport(**_inner_kwargs(verify=verify, limits=limits))

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        """Отклонить запрещённый адрес до сетевого запроса."""
        try:
            await _resolve_async(str(request.url), allow_private=self._allow_private)
        except _RequestBlockedError as exc:
            raise httpx2.ConnectError(str(exc), request=request) from exc
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        """Закрыть пул соединений."""
        await self._inner.aclose()


class GuardedHttpx2Client(httpx2.Client):
    """httpx2-клиент, закрывающий пул при сборке мусора.

    Модель LangChain хранит переданный `http_client` и не закрывает его сама,
    поэтому клиент следует lifecycle-обёрткам SDK OpenAI/Anthropic.
    """

    def __del__(self) -> None:
        """Закрыть соединения best-effort при уничтожении клиента."""
        if getattr(self, 'is_closed', True):
            return
        try:
            self.close()
        except Exception:  # noqa: BLE001 - закрытие при GC не должно ронять выход
            return


class GuardedHttpx2AsyncClient(httpx2.AsyncClient):
    """httpx2 async-клиент с best-effort закрытием при сборке мусора."""

    def __del__(self) -> None:
        """Запланировать закрытие соединений, если есть активный event loop."""
        if getattr(self, 'is_closed', True):
            return
        try:
            task = asyncio.get_running_loop().create_task(self.aclose())
        except Exception:  # noqa: BLE001 - закрытие при GC не должно ронять выход
            return
        _CLOSING_TASKS.add(task)
        task.add_done_callback(_CLOSING_TASKS.discard)
