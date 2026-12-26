"""Feedback-адаптер Langfuse: HTTP API оценок по allowlist без текста и PII."""

from __future__ import annotations

import ssl
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import SecretStr

from src.infrastructure.http.http_factory import create_single_shot_async_client
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping

_log = get_logger(__name__)

ANNOTATION_TIMEOUT_SEC: float = 1.5
SCORES_PATH = '/api/public/scores'

#: Разрешённые поля payload Langfuse score; всё остальное запрещено по построению.
_PAYLOAD_ALLOWLIST: frozenset[str] = frozenset({'id', 'traceId', 'name', 'value', 'dataType', 'metadata'})
_METADATA_ALLOWLIST: frozenset[str] = frozenset({'run_id'})
_ALLOWED_RATINGS: frozenset[int] = frozenset({-1, 0, 1})


class LangfuseFeedbackSink:
    """Публиковать HUMAN-оценку ответа в Langfuse HTTP API `/api/public/scores`."""

    def __init__(
        self,
        *,
        base_url: str,
        secret_key: SecretStr | str,
        timeout_sec: float = ANNOTATION_TIMEOUT_SEC,
        transport: httpx.AsyncBaseTransport | None = None,
        ca_certificate: str | None = None,
    ) -> None:
        """Собрать sink из явных параметров приложения."""
        self._base_url = base_url.strip().rstrip('/')
        self._secret_key = secret_key.get_secret_value() if isinstance(secret_key, SecretStr) else str(secret_key)
        self._timeout_sec = timeout_sec
        self._transport = transport
        self._ca_certificate = ca_certificate
        self._endpoint = f'{self._base_url}{SCORES_PATH}'

    @staticmethod
    def build_payload(*, trace_id: str, run_id: str, rating: int) -> dict[str, Any]:
        """Собрать JSON-тело оценки только из разрешённых полей.

        Raises:
            ValueError: Оценка вне `-1/0/1`.
        """
        if rating not in _ALLOWED_RATINGS:
            raise ValueError(f'Неподдерживаемая оценка для аннотации: {rating!r}')
        return {
            'id': f'sisyphus-feedback:{run_id}',
            'traceId': trace_id,
            'name': 'user_feedback',
            'value': rating,
            'dataType': 'NUMERIC',
            'metadata': {'run_id': run_id},
        }

    def _headers(self) -> dict[str, str]:
        """Вернуть заголовки авторизации; без ключа только Content-Type задаёт httpx."""
        headers: dict[str, str] = {}
        if self._secret_key.strip():
            headers['Authorization'] = f'Bearer {self._secret_key.strip()}'
        return headers

    def _verify(self) -> bool | ssl.SSLContext:
        """Проверка TLS: явный CA стенда либо системные корни."""
        if self._ca_certificate:
            return ssl.create_default_context(cafile=self._ca_certificate)
        return True

    async def annotate(self, *, trace_id: str, run_id: str, rating: int) -> None:
        """Отправить оценку; любой отказ остаётся WARNING и не поднимается наружу."""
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
                'оценка не отправлена в Langfuse: таймаут',
                extra={'run_id': run_id, 'reason': 'timeout', 'error_type': type(exc).__name__},
            )
            return
        except Exception as exc:  # noqa: BLE001 - наблюдаемость fail-open, сценарий не ломается
            _log.warning(
                'оценка не отправлена в Langfuse: ошибка запроса',
                extra={'run_id': run_id, 'reason': 'request_error', 'error_type': type(exc).__name__},
            )
            return
        if response.is_error:
            _log.warning(
                'Langfuse отклонил оценку',
                extra={
                    'run_id': run_id,
                    'reason': 'http_status',
                    'status_code': response.status_code,
                    'error_type': 'http_status',
                },
            )


def payload_keys_of(payload: Mapping[str, Any]) -> frozenset[str]:
    """Вернуть ключи payload для контрактных проверок allowlist."""
    return frozenset(payload)


__all__ = [
    'ANNOTATION_TIMEOUT_SEC',
    'SCORES_PATH',
    'LangfuseFeedbackSink',
    'payload_keys_of',
]
