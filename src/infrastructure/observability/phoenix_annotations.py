"""Best-effort аннотации оценок ответов в Phoenix по trace_id запуска.

Payload собирается по явному allowlist: только `trace_id`, имя аннотации,
вид HUMAN-аннотатора, результат `{label, score}`, `metadata.run_id` и
стабильный `identifier` для upsert. Текст сообщения, промпт, email,
`user_id` и `explanation` в Phoenix не отправляются; маскирование здесь не
используется, потому что запрещённых полей в payload нет по построению.

Ошибка публикации (404, 5xx, таймаут, сеть) остаётся WARNING и не меняет
сохранённую оценку. Повторов и outbox в MVP нет: трейс может ещё не успеть
попасть в коллектор, и тогда аннотация теряется намеренно.
"""

from __future__ import annotations

import logging
import ssl
from typing import TYPE_CHECKING, Any

import httpx

from src.infrastructure.http.http_factory import create_single_shot_async_client

if TYPE_CHECKING:
    from src.application.conversations.ports import FeedbackAnnotationPort, RunTraceLookupPort
    from src.application.runs.ports import RunRepositoryPort
    from src.infrastructure.config.observability import PhoenixTracingConfig

_log = logging.getLogger(__name__)

#: Короткий таймаут: UI ждёт аннотацию синхронно, чтобы не оставлять сирот.
ANNOTATION_TIMEOUT_SEC: float = 1.5

ANNOTATION_NAME = 'user_feedback'
ANNOTATION_ANNOTATOR_KIND = 'HUMAN'
ANNOTATION_PATH = '/v1/trace_annotations'

#: Оценка → `(label, score)` в контракте Phoenix.
_RATING_RESULTS: dict[int, tuple[str, int]] = {
    1: ('like', 1),
    -1: ('dislike', -1),
    0: ('cleared', 0),
}


class PhoenixFeedbackAnnotator:
    """Публиковать HUMAN-аннотацию оценки в Phoenix через HTTP API."""

    def __init__(
        self,
        *,
        config: PhoenixTracingConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_sec: float = ANNOTATION_TIMEOUT_SEC,
    ) -> None:
        """Собрать адаптер на конфиге трейсинга.

        Args:
            config: Конфиг Phoenix: базовый URL, API-ключ и CA сертификат.
            transport: httpx-транспорт для тестов; `None` — сетевой.
            timeout_sec: Таймаут одного запроса аннотации, секунды.
        """
        self._config = config
        self._transport = transport
        self._timeout_sec = timeout_sec
        self._endpoint = f'{config.base_url}{ANNOTATION_PATH}'

    @staticmethod
    def build_payload(*, trace_id: str, run_id: str, rating: int) -> dict[str, Any]:
        """Собрать JSON-тело аннотации только из разрешённых полей."""
        try:
            label, score = _RATING_RESULTS[rating]
        except KeyError as exc:
            raise ValueError(f'Неподдерживаемая оценка для аннотации: {rating!r}') from exc
        return {
            'data': [
                {
                    'trace_id': trace_id,
                    'name': ANNOTATION_NAME,
                    'annotator_kind': ANNOTATION_ANNOTATOR_KIND,
                    'result': {'label': label, 'score': score},
                    'metadata': {'run_id': run_id},
                    'identifier': f'sisyphus-feedback:{run_id}',
                }
            ]
        }

    def _headers(self) -> dict[str, str]:
        """Вернуть заголовки запроса; Authorization только при заданном ключе."""
        headers: dict[str, str] = {}
        api_key = self._config.api_key.get_secret_value() if self._config.api_key is not None else ''
        if api_key:
            headers['Authorization'] = f'Bearer {api_key}'
        return headers

    def _verify(self) -> bool | ssl.SSLContext:
        """Вернуть проверку TLS: единый CA Phoenix либо системные корни."""
        from src.agent_core.agent_tracing.ca import resolve_ca_certificate  # noqa: PLC0415 - разрыв импортного цикла

        resolution = resolve_ca_certificate(self._config.ca_certificate, validate=False)
        if resolution.error is not None:
            raise ValueError(resolution.detail or resolution.error)
        if resolution.path is not None:
            return ssl.create_default_context(cafile=resolution.path)
        return True

    async def annotate(self, *, trace_id: str, run_id: str, rating: int) -> None:
        """Отправить аннотацию; любой отказ логируется и не поднимается наружу."""
        payload = self.build_payload(trace_id=trace_id, run_id=run_id, rating=rating)
        try:
            async with create_single_shot_async_client(
                timeout=self._timeout_sec,
                verify=self._verify(),
                headers=self._headers(),
                transport=self._transport,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                response = await client.post(self._endpoint, json=payload)
        except httpx.TimeoutException as exc:
            _log.warning(
                'аннотация оценки не отправлена: таймаут Phoenix',
                extra={'run_id': run_id, 'reason': 'timeout', 'error_type': type(exc).__name__},
            )
            return
        except Exception as exc:  # noqa: BLE001 - наблюдаемость fail-open, сценарий не ломается
            _log.warning(
                'аннотация оценки не отправлена: ошибка запроса к Phoenix',
                extra={'run_id': run_id, 'reason': 'request_error', 'error_type': type(exc).__name__},
            )
            return
        if response.is_error:
            _log.warning(
                'аннотация оценки отклонена Phoenix',
                extra={
                    'run_id': run_id,
                    'reason': 'http_status',
                    'status_code': response.status_code,
                    'error_type': 'http_status',
                },
            )


class RepositoryRunTraceLookup:
    """Возвращать `trace_id` запуска через существующий run-репозиторий."""

    def __init__(self, *, runs: RunRepositoryPort) -> None:
        """Запомнить источник запусков (PostgreSQL или in-memory)."""
        self._runs = runs

    async def get_trace_id(self, run_id: str) -> str | None:
        """Вернуть trace_id записи либо `None`, если запуск или трейс отсутствует."""
        record = await self._runs.get(run_id)
        if record is None:
            return None
        trace_id = record.trace_id
        return trace_id if isinstance(trace_id, str) and trace_id else None


def build_feedback_annotation_adapters(
    config: Any,
    *,
    runs: RunRepositoryPort,
) -> tuple[FeedbackAnnotationPort, RunTraceLookupPort] | None:
    """Собрать пару annotator+lookup только при включённом трейсинге и opt-in флаге."""
    effective = config
    if hasattr(config, 'phoenix_compat') and not hasattr(config, 'collector_endpoint'):
        if getattr(config, 'backend', 'phoenix') != 'phoenix':
            return None
        effective = config.phoenix_compat()
    if not (effective.enabled and effective.feedback_annotations_enabled):
        return None
    return PhoenixFeedbackAnnotator(config=effective), RepositoryRunTraceLookup(runs=runs)


__all__ = [
    'ANNOTATION_ANNOTATOR_KIND',
    'ANNOTATION_NAME',
    'ANNOTATION_PATH',
    'ANNOTATION_TIMEOUT_SEC',
    'PhoenixFeedbackAnnotator',
    'RepositoryRunTraceLookup',
    'build_feedback_annotation_adapters',
]
