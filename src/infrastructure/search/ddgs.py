"""Поиск через ddgs (DuckDuckGo и совместимые движки) без ключа.

`ddgs` — синхронный скрейпер: нативного async API нет, поэтому вызов уходит в
выделенный ограниченный пул потоков и ограничивается общим таймаутом. Поток
нельзя отменить из `asyncio`, но собственный таймаут `DDGS` завершает
блокирующий вызов, а ограниченный пул не даёт зависшим поискам занять общий
executor приложения. Повторяются только типизированные транзиентные сбои
(`ddgs.exceptions`: таймаут/rate-limit, плюс транспорт); пустая выдача — не
ошибка, а валидный результат.

DuckDuckGo на части сетей отвечает бот-челленджем, а `ddgs` превращает это в
`DDGSException('No results found.')` — неотличимо от честного пустого ответа по
сообщению библиотеки. Поэтому пустая выдача основного движка не считается
ответом: запрос повторяется на резервном движке. Пусто у всех движков — честный
пустой результат.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import math
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

from src.application.errors import SourceUnavailableError
from src.application.search.dto import SearchResult
from src.application.search.limits import MAX_SEARCH_DOMAINS, Freshness
from src.domain.net_policy import MAX_URL_CHARS
from src.infrastructure.logging import get_logger
from src.infrastructure.search.limits import MAX_RESULT_SNIPPET_CHARS, MAX_RESULT_TITLE_CHARS

if TYPE_CHECKING:
    from src.infrastructure.http.settings import HttpConfig

__all__ = ['DdgsSearchProvider']

_log = get_logger(__name__)

#: Окна свежести ddgs: d/w/m/y.
_FRESHNESS_LIMIT: dict[str, str] = {'week': 'w', 'month': 'm', 'year': 'y'}

#: Точное сообщение ddgs 9.16.1 для пустой выдачи без ошибки движка.
_NO_RESULTS_MESSAGE = 'No results found.'

#: Сколько потоков ddgs допускается одновременно: больше — риск starvation и
#: лишнего CPU при зависшем скрейпере; лишние вызовы ждут своей очереди.
_SEARCH_WORKERS = 4

#: Пул создаётся лениво один раз на процесс и переиспользуется вызовами.
_executor_lock = threading.Lock()
_executor: ThreadPoolExecutor | None = None


def _search_executor() -> ThreadPoolExecutor:
    """Вернуть общий ограниченный пул для синхронных вызовов ddgs."""
    global _executor  # noqa: PLW0603 - один пул на процесс
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=_SEARCH_WORKERS, thread_name_prefix='sisyphus-ddg')
        return _executor


async def _run_search_sync(**kwargs: Any) -> list[dict[str, Any]]:
    """Выполнить `_search_sync` в ограниченном пуле; отмена лишь бросает future."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_search_executor(), functools.partial(_search_sync, **kwargs))


class DdgsSearchProvider:
    """Поисковый провайдер ddgs.

    Attributes:
        name: Имя провайдера в логах и метриках.
    """

    name = 'ddg'

    def __init__(  # плоский набор настроек движка из конфига
        self,
        *,
        http_config: HttpConfig,
        region: str,
        safesearch: str,
        backend: str,
        fallback_backend: str = '',
        wikipedia_region: str = 'ru-ru',
    ) -> None:
        """Собрать провайдер.

        Args:
            http_config: Общая HTTP-политика: таймаут, число попыток, backoff и
                джиттер; локальных копий этих значений у провайдера нет.
            region: Регион поиска (`wt-wt` — без региона).
            safesearch: Уровень безопасного поиска.
            backend: Движок ddgs.
            fallback_backend: Движок на случай пустой выдачи основного; пустая
                строка отключает резерв.
            wikipedia_region: Регион движка Википедии в виде `xx-yy`: движок
                берёт из него языковой поддомен, поэтому `wt-wt` даёт
                несуществующий хост.
        """
        self._http_config = http_config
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
        freshness: Freshness = 'any',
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
        freshness: Freshness,
        include_domains: tuple[str, ...],
        started: datetime,
    ) -> tuple[SearchResult, ...]:
        """Опросить один движок с повторами транзиентных сбоев.

        Returns:
            Найденные страницы; пустой кортеж — движок ответил без результатов.

        Raises:
            SourceUnavailableError: Все попытки исчерпаны или отказ терминальный.
        """
        attempts = max(1, self._http_config.attempts)
        timeout = self._http_config.timeout
        last_error: BaseException | None = None
        for attempt in range(1, attempts + 1):
            try:
                async with asyncio.timeout(timeout):
                    raw = await _run_search_sync(
                        query=query,
                        max_results=max_results,
                        region=self._wikipedia_region if backend == 'wikipedia' else self._region,
                        safesearch=self._safesearch,
                        backend=backend,
                        timelimit=_FRESHNESS_LIMIT.get(freshness),
                        include_domains=include_domains,
                        timeout=min(30, max(1, math.ceil(timeout))),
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
            except Exception as exc:  # noqa: BLE001 - граница внешней библиотеки
                if _is_empty_results_error(exc):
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
                if not _is_retryable(exc):
                    break
            if attempt < attempts:
                await asyncio.sleep(
                    _delay(
                        self._http_config.backoff_factor,
                        self._http_config.jitter_factor,
                        attempt,
                    )
                )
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
    domains = _normalize_domains(include_domains)
    scoped_query = _site_filter(domains) + query if domains else query
    with DDGS(timeout=timeout) as client:
        return list(client.text(scoped_query, **kwargs))


def _normalize_domains(domains: tuple[str, ...]) -> tuple[str, ...]:
    """Оставить непустые домены в нижнем регистре и в пределах лимита."""
    normalized: list[str] = []
    for domain in domains:
        host = str(domain).strip().strip('.').lower()
        if host:
            normalized.append(host)
        if len(normalized) >= MAX_SEARCH_DOMAINS:
            break
    return tuple(normalized)


def _site_filter(domains: tuple[str, ...]) -> str:
    """Собрать префикс запроса с ограничением доменов."""
    return ' OR '.join(f'site:{domain}' for domain in domains) + ' '


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    """Совпадает ли хост с доменом или его поддоменом, без подстроковых обходов."""
    if not host:
        return False
    return any(host == domain or host.endswith(f'.{domain}') for domain in domains)


def _parse_results(raw: list[dict[str, Any]], *, include_domains: tuple[str, ...]) -> tuple[SearchResult, ...]:
    """Привести ответ ddgs к нейтральным результатам."""
    results: list[SearchResult] = []
    allowed = _normalize_domains(include_domains)
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get('href') or item.get('url') or '').strip()
        if not url:
            continue
        host = (urlsplit(url).hostname or '').rstrip('.').lower()
        if allowed and not _host_matches(host, allowed):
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


def _is_empty_results_error(exc: BaseException) -> bool:
    """Отличить пустую выдачу ddgs 9.16.1 от ошибки движка по контракту библиотеки.

    Библиотека бросает `DDGSException('No results found.')` как сигнал «ни один
    движок не дал результатов»; ошибки движков приходят обёрнутыми исключением в
    `args` (или подклассом `TimeoutException`/`RatelimitException`).
    """
    return type(exc) is DDGSException and exc.args == (_NO_RESULTS_MESSAGE,)


def _is_retryable(exc: BaseException) -> bool:
    """Повторять только транзиентные типы и обёрнутые в `DDGSException` причины."""
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (TimeoutError, OSError, TimeoutException, RatelimitException)):
            return True
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        pending.extend(arg for arg in current.args if isinstance(arg, BaseException))
    return False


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
