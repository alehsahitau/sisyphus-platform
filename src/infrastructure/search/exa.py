"""Поиск через Exa (`POST /search`) с highlights и фиксированной выдачей.

Почему не официальный SDK: у `exa-py` таймаут по умолчанию 600 секунд, а без
явного `contents` он запрашивает полный текст до 10 000 символов. Для агентного
поиска нужны свой таймаут, ровно `highlights` и 10 результатов, поэтому запрос
собирается напрямую через `httpx`, а повторы настраиваются по HTTP-статусам.

Секрет живёт только в заголовке запроса: ни ключ, ни текст запроса не пишутся
в лог. В лог уходят провайдер, длина/хэш запроса, статус и длительность.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from httpx_retries import Retry, RetryTransport

from src.application.errors import SourceUnavailableError
from src.application.search.dto import SearchResult
from src.domain.net_policy import MAX_URL_CHARS
from src.infrastructure.logging import get_logger
from src.infrastructure.search.limits import MAX_RESULT_SNIPPET_CHARS, MAX_RESULT_TITLE_CHARS

__all__ = ['ExaSearchProvider']

_log = get_logger(__name__)

#: Статусы, при которых запрос имеет смысл повторить.
_RETRY_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

#: Статусы, после которых провайдер не имеет смысла вызывать до смены ключа/пополнения.
_CRITICAL_STATUSES: frozenset[int] = frozenset({401, 402, 403})

#: С этого кода ответ считается ошибкой провайдера.
_HTTP_ERROR_STATUS = 400

#: Окна свежести в днях.
_FRESHNESS_DAYS: dict[str, int] = {'week': 7, 'month': 31, 'year': 366}


class ExaSearchProvider:
    """Поисковый провайдер Exa.

    Attributes:
        name: Имя провайдера в логах и метриках.
    """

    name = 'exa'

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        timeout_sec: float,
        attempts: int,
        backoff_factor: float,
        jitter_factor: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Собрать провайдер.

        Args:
            api_key: Ключ Exa; пустая строка означает «не настроен».
            base_url: HTTPS-endpoint Exa.
            timeout_sec: Таймаут одного HTTP-запроса.
            attempts: Общее число попыток, включая первую.
            backoff_factor: База экспоненциальной задержки.
            jitter_factor: Доля случайного разброса задержки.
            transport: Подмена транспорта для тестов; по умолчанию реальный TLS.
        """
        self._api_key = api_key.strip()
        self._base_url = base_url.rstrip('/')
        self._timeout = timeout_sec
        self._attempts = attempts
        self._backoff = backoff_factor
        self._jitter = jitter_factor
        self._transport = transport

    def available(self) -> bool:
        """Вернуть `True`, если задан ключ."""
        return bool(self._api_key)

    async def search(
        self,
        query: str,
        *,
        max_results: int,
        freshness: str = 'any',
        include_domains: tuple[str, ...] = (),
        engine: str = '',
    ) -> tuple[SearchResult, ...]:
        """Выполнить поиск в Exa.

        Raises:
            SourceUnavailableError: Провайдер ответил ошибкой или не ответил;
                `details['critical']` показывает, повтор бессмысленен.
        """
        if engine:
            raise SourceUnavailableError(
                'Провайдер Exa не поддерживает запрошенный источник.',
                details={'critical': False, 'reason': 'unsupported_engine', 'provider': self.name},
            )
        if not self._api_key:
            raise SourceUnavailableError(
                'Поисковый провайдер не настроен.',
                details={'critical': True, 'provider': self.name},
            )
        body: dict[str, Any] = {
            'query': query,
            'numResults': max_results,
            'type': 'auto',
            'contents': {'highlights': True},
        }
        if include_domains:
            body['includeDomains'] = list(include_domains)
        start = _published_after(freshness)
        if start:
            body['startPublishedDate'] = start
        started = datetime.now(tz=UTC)
        try:
            payload = await self._request(body)
        except SourceUnavailableError:
            raise
        except Exception as exc:
            _log.warning(
                'exa: поиск не выполнен',
                extra={
                    'provider': self.name,
                    'query_len': len(query),
                    'query_sha256': _digest(query),
                    'elapsed_ms': _elapsed_ms(started),
                    'error_type': type(exc).__name__,
                },
            )
            raise SourceUnavailableError(
                'Поисковый провайдер временно недоступен.',
                details={'critical': False, 'provider': self.name},
            ) from exc
        results = _parse_results(payload)
        _log.info(
            'exa: поиск выполнен',
            extra={
                'provider': self.name,
                'query_len': len(query),
                'query_sha256': _digest(query),
                'results': len(results),
                'elapsed_ms': _elapsed_ms(started),
            },
        )
        return results

    async def _request(self, body: dict[str, Any]) -> dict[str, Any]:
        """Отправить запрос с политикой повторов по статусам."""
        if self._transport is not None:
            transport: httpx.AsyncBaseTransport = self._transport
        else:
            transport = RetryTransport(
                transport=httpx.AsyncHTTPTransport(verify=True),
                retry=Retry(
                    total=max(0, self._attempts - 1),
                    backoff_factor=self._backoff,
                    backoff_jitter=self._jitter,
                    status_forcelist=_RETRY_STATUSES,
                    allowed_methods=('POST',),
                    respect_retry_after_header=True,
                ),
            )
        async with httpx.AsyncClient(
            base_url=self._base_url,
            timeout=self._timeout,
            transport=transport,
            headers={'Authorization': f'Bearer {self._api_key}'},
            trust_env=False,
        ) as client:
            response = await client.post('/search', json=body)
        if response.status_code in _CRITICAL_STATUSES:
            raise SourceUnavailableError(
                'Поисковый провайдер отклонил доступ.',
                details={'critical': True, 'provider': self.name, 'status': response.status_code},
            )
        if response.status_code >= _HTTP_ERROR_STATUS:
            raise SourceUnavailableError(
                'Поисковый провайдер вернул ошибку.',
                details={'critical': False, 'provider': self.name, 'status': response.status_code},
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise SourceUnavailableError(
                'Поисковый провайдер вернул некорректный ответ.',
                details={'critical': False, 'provider': self.name},
            ) from exc
        return data if isinstance(data, dict) else {}


def _parse_results(payload: dict[str, Any]) -> tuple[SearchResult, ...]:
    """Привести ответ Exa к нейтральным результатам."""
    raw = payload.get('results')
    if not isinstance(raw, list):
        return ()
    results: list[SearchResult] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get('url') or '').strip()
        if not url:
            continue
        title = str(item.get('title') or '').strip() or url
        snippet = _snippet(item)
        results.append(
            SearchResult(
                title=title[:MAX_RESULT_TITLE_CHARS],
                url=url[:MAX_URL_CHARS],
                snippet=snippet,
                published=str(item.get('publishedDate') or ''),
            )
        )
    return tuple(results)


def _snippet(item: dict[str, Any]) -> str:
    """Собрать короткий фрагмент из highlights/summary/text."""
    highlights = item.get('highlights')
    if isinstance(highlights, list):
        parts = [str(part).strip() for part in highlights if str(part).strip()]
        if parts:
            return ' '.join(parts)[:MAX_RESULT_SNIPPET_CHARS]
    for key in ('summary', 'text'):
        value = item.get(key)
        if isinstance(value, str):
            text = str(value).strip()
            if text:
                return text[:MAX_RESULT_SNIPPET_CHARS]
    return ''


def _published_after(freshness: str) -> str:
    """Перевести окно свежести в ISO-дату начала периода."""
    days = _FRESHNESS_DAYS.get(freshness.strip().lower())
    if not days:
        return ''
    return (datetime.now(tz=UTC) - timedelta(days=days)).date().isoformat()


def _digest(value: str) -> str:
    """Короткий хэш запроса для корреляции логов без раскрытия текста."""
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]


def _elapsed_ms(started: datetime) -> int:
    """Длительность операции в миллисекундах."""
    return int((datetime.now(tz=UTC) - started).total_seconds() * 1000)
