"""Каталог моделей OpenAI-совместимого провайдера: `GET {base_url}/models`.

Ответ разбирается по контракту OpenAI: `{"data": [{"id": "..."}, ...]}`.
Дополнительно извлекаются capability-метаданные записи (контекст, модальности,
tools, reasoning): неизвестные и некорректные поля игнорируются. Провайдер
задаёт стенд, поэтому адрес и ключ не пользовательские; ключ в лог не попадает,
а отказ доступа (401/403) помечается критическим — повтор бессмысленен.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

from src.agent_core.models.capabilities import parse_openai_compatible_item
from src.application.errors import SourceUnavailableError
from src.application.llm.dto import ModelDescriptor
from src.infrastructure.http.http_factory import create_single_shot_async_client
from src.infrastructure.llm.capability_resolver import to_model_capability
from src.infrastructure.logging import get_logger

__all__ = ['OpenAIModelCatalog']

if TYPE_CHECKING:
    from collections.abc import Mapping


_log = get_logger(__name__)

#: С этого кода ответ считается ошибкой провайдера.
_HTTP_ERROR = 400

#: Коды отказа доступа: ключ или права не подходят.
_HTTP_DENIED = frozenset({401, 403})


class OpenAIModelCatalog:
    """HTTP-адаптер каталога моделей и их метаданных."""

    def __init__(
        self,
        *,
        timeout_sec: float = 5.0,
        headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Собрать адаптер.

        Args:
            timeout_sec: Таймаут запроса каталога.
            headers: Заголовки провайдера (`User-Agent`, идентификатор сессии):
                без них шлюз может отклонить и каталог.
            transport: Транспорт httpx (тесты); по умолчанию сетевой.
        """
        self._timeout = timeout_sec
        self._headers = dict(headers or {})
        self._transport = transport

    async def list_models(self, *, base_url: str, api_key: str) -> tuple[str, ...]:
        """Вернуть идентификаторы моделей провайдера.

        Raises:
            SourceUnavailableError: Провайдер недоступен, ответил отказом или
                прислал неожиданный формат.
        """
        descriptors = await self.list_descriptors(base_url=base_url, api_key=api_key)
        return tuple(item.id for item in descriptors)

    async def list_descriptors(self, *, base_url: str, api_key: str) -> tuple[ModelDescriptor, ...]:
        """Вернуть модели провайдера вместе с разобранными capability-метаданными.

        Raises:
            SourceUnavailableError: Провайдер недоступен, ответил отказом или
                прислал неожиданный формат.
        """
        url = f'{base_url.rstrip("/")}/models'
        payload = await self._fetch_payload(url=url, api_key=api_key)
        return _descriptors(payload, source_ref=url)

    async def _fetch_payload(self, *, url: str, api_key: str) -> Any:
        """Запросить `/models` и вернуть JSON; ошибки переводятся в `SourceUnavailableError`."""
        headers = dict(self._headers)
        if api_key:
            headers['Authorization'] = f'Bearer {api_key}'
        try:
            async with create_single_shot_async_client(
                timeout=self._timeout,
                headers=headers,
                transport=self._transport,
            ) as client:
                response = await client.get(url)
        except httpx.HTTPError as exc:
            _log.warning(
                'каталог моделей провайдера недоступен',
                extra={'error_type': type(exc).__name__},
            )
            raise SourceUnavailableError(
                'Провайдер по умолчанию недоступен.',
                details={'critical': False, 'provider': 'server'},
            ) from exc
        if response.status_code in _HTTP_DENIED:
            raise SourceUnavailableError(
                'Провайдер по умолчанию отклонил ключ доступа.',
                details={'critical': True, 'provider': 'server', 'status': response.status_code},
            )
        if response.status_code >= _HTTP_ERROR:
            raise SourceUnavailableError(
                f'Провайдер по умолчанию вернул HTTP {response.status_code}.',
                details={'critical': False, 'provider': 'server', 'status': response.status_code},
            )
        try:
            return response.json()
        except ValueError as exc:
            raise SourceUnavailableError(
                'Провайдер по умолчанию вернул некорректный каталог моделей.',
                details={'critical': False, 'provider': 'server'},
            ) from exc

    def __repr__(self) -> str:
        """Не раскрывать ключ и сетевые детали в отладочном выводе."""
        return f'OpenAIModelCatalog(timeout_sec={self._timeout})'


def _descriptors(payload: Any, *, source_ref: str) -> tuple[ModelDescriptor, ...]:
    """Разобрать каталог, сохранив порядок и убрав дубли id.

    Raises:
        SourceUnavailableError: Тело ответа не соответствует контракту OpenAI.
    """
    data = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise SourceUnavailableError(
            'Провайдер по умолчанию вернул некорректный каталог моделей.',
            details={'critical': False, 'provider': 'server'},
        )
    result: list[ModelDescriptor] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get('id') or '').strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        parsed = parse_openai_compatible_item(item, source_ref=source_ref)
        result.append(ModelDescriptor(id=model_id, capability=to_model_capability(parsed)))
    return tuple(result)
