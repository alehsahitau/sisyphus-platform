"""Поиск через ddgs (DuckDuckGo и совместимые движки) без ключа.

`ddgs` — синхронный скрейпер: нативного async API нет, поэтому вызов уходит в
поток и ограничивается общим таймаутом. Повторяются только транзиентные сбои
(таймаут, rate-limit, транспорт); пустая выдача — валидный результат.

DuckDuckGo на части сетей отвечает бот-челленджем, а `ddgs` превращает это в
`No results found.` — неотличимо от честного пустого ответа. Поэтому пустая
выдача основного движка не считается ответом: запрос повторяется на резервном
движке. Пусто у всех движков — честный пустой результат.
"""

from __future__ import annotations

import asyncio
import hashlib
import random
from datetime import UTC, datetime
from typing import Any

from src.application.errors import SourceUnavailableError
from src.application.search.dto import SearchResult
from src.domain.net_policy import MAX_URL_CHARS
from src.infrastructure.logging import get_logger
from src.infrastructure.search.limits import MAX_RESULT_SNIPPET_CHARS, MAX_RESULT_TITLE_CHARS

__all__ = ['DdgsSearchProvider']

_log = get_logger(__name__)

#: Окна свежести ddgs: d/w/m/y.
_FRESHNESS_LIMIT: dict[str, str] = {'week': 'w', 'month': 'm', 'year': 'y'}

#: Имена исключений ddgs, при которых повтор оправдан.
_RETRYABLE_ERROR_NAMES: frozenset[str] = frozenset({'RatelimitException', 'TimeoutException', 'DDGSException'})


class DdgsSearchProvider:
    """Поисковый провайдер ddgs.

    Attributes:
        name: Имя провайдера в логах и метриках.
    """

    name = 'ddg'

    def __init__(  # noqa: PLR0913 - плоский набор настроек движка из конфига
        self,
        *,
        timeout_sec: float,
        attempts: int,
        backoff_factor: float,
        jitter_factor: float,
        region: str,
        safesearch: str,
        backend: str,
        fallback_backend: str = '',
        wikipedia_region: str = 'ru-ru',
    ) -> None:
        """Собрать провайдер.

        Args:
            timeout_sec: Общий таймаут одного поиска.
            attempts: Общее число попыток, включая первую.
            backoff_factor: База экспоненциальной задержки.
            jitter_factor: Доля случайного разброса задержки.
            region: Регион поиска (`wt-wt` — без региона).
            safesearch: Уровень безопасного поиска.
            backend: Движок ddgs.
            fallback_backend: Движок на случай пустой выдачи основного; пустая
                строка отключает резерв.
            wikipedia_region: Регион движка Википедии в виде `xx-yy`: движок
                берёт из него языковой поддомен, поэтому `wt-wt` даёт
                несуществующий хост.
        """
        self._timeout = timeout_sec
        self._attempts = attempts
        self._backoff = backoff_factor
        self._jitter = jitter_factor
        self._region = region
        self._safesearch = safesearch
        self._backend = backend
        self._fallback = fallback_backend
        self._wikipedia_region = wikipedia_region

    def available(self) -> bool:
        """Поисковый провайдер ddgs не требует ключа и доступен при включённом конфиге."""
        return True

    async def search(
        self,
        query: str,
        *,
        max_results: int,
        freshness: str = 'any',
        include_domains: tuple[str, ...] = (),
        engine: str = '',
    ) -> tuple[SearchResult, ...]:
        """Выполнить поиск в ddgs.

        `engine` — явный движок (`wikipedia`); резервная цепочка тогда не
        используется, иначе подмена источника выдала бы не тот ответ.

        Raises:
            SourceUnavailableError: Все попытки исчерпаны.
        """
        started = datetime.now(tz=UTC)
        empty = False
        last_error: SourceUnavailableError | None = None
        backends = (engine,) if engine else self._backends
        for backend in backends:
            try:
                results = await self._search_backend(
                    backend,
                    query,
                    max_results=max_results,
                    freshness=freshness,
                    include_domains=include_domains,
                    started=started,
                )
            except SourceUnavailableError as exc:
                last_error = exc
                continue
            if results:
                return results
            empty = True
        if empty:
            _log.info(
                'ddg: движки не дали результатов',
                extra={
                    'provider': self.name,
                    'query_len': len(query),
                    'query_sha256': _digest(query),
                    'backends': list(backends),
                    'elapsed_ms': _elapsed_ms(started),
                },
            )
            return ()
        raise last_error or SourceUnavailableError(
            'Поисковый провайдер временно недоступен.',
            details={'critical': False, 'provider': self.name},
        )

    @property
    def _backends(self) -> tuple[str, ...]:
        """Движки в порядке попытки: основной и, если задан, резервный."""
        if self._fallback and self._fallback != self._backend:
            return (self._backend, self._fallback)
        return (self._backend,)

    async def _search_backend(
        self,
        backend: str,
        query: str,
        *,
        max_results: int,
        freshness: str,
        include_domains: tuple[str, ...],
        started: datetime,
    ) -> tuple[SearchResult, ...]:
        """Опросить один движок с повторами транзиентных сбоев.

        Returns:
            Найденные страницы; пустой кортеж — движок ответил без результатов.

        Raises:
            SourceUnavailableError: Все попытки исчерпаны или отказ терминальный.
        """
        last_error: BaseException | None = None
        for attempt in range(1, self._attempts + 1):
            try:
                async with asyncio.timeout(self._timeout):
                    raw = await asyncio.to_thread(
                        _search_sync,
                        query=query,
                        max_results=max_results,
                        region=self._wikipedia_region if backend == 'wikipedia' else self._region,
                        safesearch=self._safesearch,
                        backend=backend,
                        timelimit=_FRESHNESS_LIMIT.get(freshness.strip().lower()),
                        include_domains=include_domains,
                        timeout=min(30, max(1, int(self._timeout))),
                    )
                results = _parse_results(raw, include_domains=include_domains)
                _log.info(
                    'ddg: поиск выполнен',
                    extra={
                        'provider': self.name,
                        'backend': backend,
                        'query_len': len(query),
                        'query_sha256': _digest(query),
                        'results': len(results),
                        'attempt': attempt,
                        'elapsed_ms': _elapsed_ms(started),
                    },
                )
                return results
            except (TimeoutError, OSError) as exc:
                last_error = exc
            except Exception as exc:  # noqa: BLE001 - граница внешней библиотеки
                if _is_empty_result(exc):
                    _log.info(
                        'ddg: движок ничего не вернул',
                        extra={
                            'provider': self.name,
                            'backend': backend,
                            'query_len': len(query),
                            'attempt': attempt,
                        },
                    )
                    return ()
                last_error = exc
                if not _retryable(exc):
                    break
            if attempt < self._attempts:
                await asyncio.sleep(_delay(self._backoff, self._jitter, attempt))
        _log.warning(
            'ddg: движок не ответил',
            extra={
                'provider': self.name,
                'backend': backend,
                'query_len': len(query),
                'query_sha256': _digest(query),
                'elapsed_ms': _elapsed_ms(started),
                'error_type': type(last_error).__name__ if last_error else 'unknown',
            },
        )
        raise SourceUnavailableError(
            'Поисковый провайдер временно недоступен.',
            details={'critical': False, 'provider': self.name},
        ) from last_error


def _search_sync(
    *,
    query: str,
    max_results: int,
    region: str,
    safesearch: str,
    backend: str,
    timelimit: str | None,
    include_domains: tuple[str, ...],
    timeout: int,
) -> list[dict[str, Any]]:
    """Синхронный вызов ddgs (исполняется в отдельном потоке)."""
    try:
        from ddgs import DDGS  # noqa: PLC0415 - тяжёлый импорт только на пути поиска
    except ImportError as exc:  # pragma: no cover - защита от неполной установки
        raise SourceUnavailableError(
            'Поисковый провайдер не установлен.',
            details={'critical': True, 'provider': 'ddg'},
        ) from exc
    kwargs: dict[str, Any] = {
        'region': region,
        'safesearch': safesearch,
        'max_results': max_results,
        'backend': backend,
    }
    if timelimit:
        kwargs['timelimit'] = timelimit
    scoped_query = _site_filter(include_domains) + query if include_domains else query
    with DDGS(timeout=timeout) as client:
        return list(client.text(scoped_query, **kwargs))


def _site_filter(domains: tuple[str, ...]) -> str:
    """Собрать префикс запроса с ограничением доменов."""
    return ' OR '.join(f'site:{domain}' for domain in domains[:5]) + ' '


def _parse_results(raw: list[dict[str, Any]], *, include_domains: tuple[str, ...]) -> tuple[SearchResult, ...]:
    """Привести ответ ddgs к нейтральным результатам."""
    results: list[SearchResult] = []
    allowed = tuple(domain.lower() for domain in include_domains)
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get('href') or item.get('url') or '').strip()
        if not url:
            continue
        if allowed and not any(domain in url.lower() for domain in allowed):
            continue
        title = str(item.get('title') or '').strip() or url
        snippet = str(item.get('body') or item.get('snippet') or '').strip()[:MAX_RESULT_SNIPPET_CHARS]
        results.append(
            SearchResult(
                title=title[:MAX_RESULT_TITLE_CHARS],
                url=url[:MAX_URL_CHARS],
                snippet=snippet,
                published=str(item.get('date') or ''),
            )
        )
    return tuple(results)


def _retryable(exc: BaseException) -> bool:
    """Повторять ли ошибку ddgs."""
    if isinstance(exc, (TimeoutError, OSError)):
        return True
    return type(exc).__name__ in _RETRYABLE_ERROR_NAMES


def _is_empty_result(exc: BaseException) -> bool:
    """Отличить «ничего не найдено» от реального сбоя."""
    return 'no results found' in str(exc).strip().lower()


def _delay(backoff: float, jitter: float, attempt: int) -> float:
    """Экспоненциальная задержка с равномерным джиттером."""
    base = max(0.0, backoff) * (2 ** (attempt - 1))
    spread = base * max(0.0, min(1.0, jitter))
    return float(base + random.uniform(-spread, spread)) if spread else float(base)  # noqa: S311 - джиттер, не криптография


def _digest(value: str) -> str:
    """Короткий хэш запроса для корреляции логов без раскрытия текста."""
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]


def _elapsed_ms(started: datetime) -> int:
    """Длительность операции в миллисекундах."""
    return int((datetime.now(tz=UTC) - started).total_seconds() * 1000)
