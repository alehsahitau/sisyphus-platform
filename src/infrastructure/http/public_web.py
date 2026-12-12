"""Безопасное чтение публичных HTTP(S)-документов.

SSRF-защита: только http/https, запрет localhost/private/link-local/metadata,
проверка **каждого** redirect, ограничение портов 80/443, размера и времени,
без cookies и пользовательской сессии. Текст помечается как недоверенный на
уровне инструмента.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from hashlib import sha256
from urllib.parse import urljoin, urlsplit

import httpx

from src.application.errors import SourceUnavailableError
from src.application.search.dto import FetchedDocument
from src.infrastructure.http.limits import FIRST_ERROR_STATUS, MAX_REDIRECTS, MAX_TEXT_CHARS
from src.infrastructure.http.url_guard import UrlGuard, html_to_text
from src.infrastructure.logging import get_logger

__all__ = ['HttpPublicWeb']

_log = get_logger(__name__)

#: Максимум байт ответа; больше — обрезаем и помечаем `truncated`.
_MAX_BYTES = 2_000_000

#: Допустимые MIME-типы публичных документов.
_ALLOWED_MIME = (
    'text/html',
    'text/plain',
    'text/markdown',
    'application/json',
    'application/xml',
    'text/xml',
)


class HttpPublicWeb:
    """`PublicWebPort` поверх `httpx` с ручными redirect'ами."""

    def __init__(
        self,
        *,
        timeout_sec: float = 10.0,
        total_timeout_sec: float | None = None,
        max_bytes: int = _MAX_BYTES,
        extra_allowed_hosts: frozenset[str] = frozenset(),
    ) -> None:
        """Собрать клиент с таймаутом, лимитом и гардом.

        Args:
            timeout_sec: Таймаут одного запроса.
            total_timeout_sec: Общий дедлайн на весь fetch (DNS, redirect'ы и тело);
                по умолчанию — двойной запросный таймаут, но не меньше запросного.
            max_bytes: Верхняя граница тела ответа.
            extra_allowed_hosts: Исключения гарда; только для тестов и локальной разработки.
        """
        self._timeout = timeout_sec
        self._total_timeout = (
            total_timeout_sec if total_timeout_sec is not None else max(timeout_sec * 2, timeout_sec + 10.0)
        )
        self._max_bytes = max_bytes
        self._guard = UrlGuard(extra_allowed_hosts=extra_allowed_hosts)

    async def fetch(self, url: str, *, max_chars: int = MAX_TEXT_CHARS) -> FetchedDocument:
        """Загрузить документ, проверяя каждый шаг и укладываясь в общий дедлайн.

        Raises:
            SourceUnavailableError: Если источник недоступен, запрещён или не
                уложился в общий дедлайн.
        """
        try:
            async with asyncio.timeout(self._total_timeout):
                return await self._fetch(url, max_chars=max_chars)
        except TimeoutError as exc:
            _log.warning(
                'внешний источник не ответил вовремя',
                extra={'host': urlsplit(url).hostname, 'timeout_sec': self._total_timeout},
            )
            raise SourceUnavailableError('Источник не ответил в отведённое время.') from exc

    async def _fetch(self, url: str, *, max_chars: int) -> FetchedDocument:
        """Выполнить один fetch без собственного дедлайна (его задаёт `fetch`)."""
        current = self._guard.validate(url)
        headers = {'User-Agent': 'SisyphusPlatform/1.0 (+https://github.com/alehsahitau/sisyphus-platform)'}
        async with httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=False,
            headers=headers,
            trust_env=False,
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                await self._guard.ensure_public_host(current)
                try:
                    async with client.stream('GET', current) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get('location', '')
                            if not location:
                                raise SourceUnavailableError('Redirect без Location.')
                            current = self._guard.validate(urljoin(current, location))
                            continue
                        if response.status_code >= FIRST_ERROR_STATUS:
                            _log.warning(
                                'внешний источник вернул ошибку',
                                extra={'host': urlsplit(current).hostname, 'status': response.status_code},
                            )
                            raise SourceUnavailableError(f'Источник вернул HTTP {response.status_code}.')
                        mime = (response.headers.get('content-type') or '').split(';')[0].strip().lower()
                        if mime and not any(mime.startswith(allowed) for allowed in _ALLOWED_MIME):
                            _log.warning(
                                'внешний источник вернул неподдерживаемый MIME',
                                extra={'host': urlsplit(current).hostname, 'mime': mime},
                            )
                            raise SourceUnavailableError(f'MIME-тип {mime!r} не поддерживается.')
                        chunks: list[bytes] = []
                        size = 0
                        truncated = False
                        async for chunk in response.aiter_bytes():
                            size += len(chunk)
                            if size > self._max_bytes:
                                chunks.append(chunk[: max(0, self._max_bytes - (size - len(chunk)))])
                                truncated = True
                                break
                            chunks.append(chunk)
                        body = b''.join(chunks)
                        break
                except httpx.HTTPError as exc:
                    _log.warning(
                        'внешний источник недоступен',
                        extra={'host': urlsplit(current).hostname, 'error_type': type(exc).__name__},
                    )
                    raise SourceUnavailableError('Источник временно недоступен.') from exc
            else:
                _log.warning('внешний источник превысил лимит redirect', extra={'host': urlsplit(url).hostname})
                raise SourceUnavailableError("Слишком много redirect'ов.")
        raw = body.decode('utf-8', errors='replace')
        text = html_to_text(raw) if mime.startswith('text/html') else raw
        text = text[:max_chars]
        if len(text) == max_chars:
            truncated = True
        _log.debug(
            'внешний документ загружен',
            extra={
                'host': urlsplit(current).hostname,
                'bytes': size,
                'chars': len(text),
                'truncated': truncated,
            },
        )
        return FetchedDocument(
            url=url,
            final_url=current,
            status_code=200,
            mime_type=mime or 'text/plain',
            text=text,
            content_hash=sha256(text.encode('utf-8')).hexdigest(),
            truncated=truncated,
            fetched_at=datetime.now(tz=UTC).isoformat(),
            metadata={'final_url': current, 'render_engine': 'http'},
        )
