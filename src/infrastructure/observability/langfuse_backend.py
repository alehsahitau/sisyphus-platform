"""Langfuse adapter: OTLP HTTP и allowlist feedback через Scores API."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from pydantic import SecretStr

from src.agent_core.agent_tracing.policy import ExporterDescriptor, ExporterPlan, TracingPolicy
from src.infrastructure.observability.otlp import build_otlp_exporter
from src.infrastructure.observability.spi import BackendCapabilities, BaseObservabilityBackend, extract_section

INGESTION_VERSION = '4'
OTLP_BASE_PATH = '/api/public/otel'
OTLP_TRACES_PATH = f'{OTLP_BASE_PATH}/v1/traces'


def _secret_value(value: SecretStr | str | None) -> str:
    """Вернуть строковое значение секрета либо пустую строку."""
    if value is None:
        return ''
    if isinstance(value, SecretStr):
        return value.get_secret_value().strip()
    return str(value).strip()


class LangfuseBackend(BaseObservabilityBackend):
    """Backend Langfuse: HTTP OTLP `/api/public/otel`, Bearer-секрет и project header."""

    id = 'langfuse'
    display_name = 'Langfuse'

    def __init__(
        self,
        config: Any | None = None,
        *,
        base_url: str | None = None,
        project_id: str | None = None,
        secret_key: SecretStr | str | None = None,
        ca_certificate: str | None = None,
        feedback_enabled: bool | None = None,
        timeout_seconds: float | None = None,
        session: Any = None,
    ) -> None:
        """Принять нейтральный конфиг/секцию и явные override-поля."""
        _, section = extract_section(config, 'langfuse')
        super().__init__(config)
        resolved_base = base_url if base_url is not None else getattr(section, 'base_url', 'https://cloud.langfuse.com')
        self._base_url = str(resolved_base).strip().rstrip('/')
        public_key = str(getattr(section, 'public_key', '') or '').strip()
        resolved_project = project_id if project_id is not None else getattr(section, 'project_id', '')
        self._project_id = str(resolved_project or '').strip() or public_key
        resolved_secret = secret_key if secret_key is not None else getattr(section, 'secret_key', None)
        self._secret_key = _secret_value(resolved_secret)
        self._ca_certificate = (
            ca_certificate if ca_certificate is not None else getattr(section, 'ca_certificate', None)
        )
        resolved_feedback = (
            feedback_enabled if feedback_enabled is not None else getattr(section, 'feedback_enabled', True)
        )
        self._feedback_enabled = bool(resolved_feedback)
        resolved_timeout = timeout_seconds if timeout_seconds is not None else getattr(section, 'timeout_seconds', 10.0)
        self._timeout_seconds = float(resolved_timeout)
        self._session = session

    @property
    def capabilities(self) -> BackendCapabilities:
        """Feedback доступен только с секретом и включённой опцией."""
        if not self._feedback_enabled:
            return BackendCapabilities(
                spans=True,
                feedback=False,
                feedback_reason='feedback_disabled',
                trace_lookup=False,
            )
        if not self._secret_key:
            return BackendCapabilities(
                spans=True,
                feedback=False,
                feedback_reason='missing_secret',
                trace_lookup=False,
            )
        return BackendCapabilities(spans=True, feedback=True, trace_lookup=False)

    def describe_exporter(self, policy: TracingPolicy) -> ExporterDescriptor:
        """Описать OTLP HTTP endpoint и обязательные заголовки Langfuse."""
        del policy
        headers: dict[str, str] = {
            'x-langfuse-ingestion-version': INGESTION_VERSION,
        }
        if self._secret_key:
            headers['Authorization'] = f'Bearer {self._secret_key}'
        if self._project_id:
            headers['langfuse-project-id'] = self._project_id
        return ExporterDescriptor(
            endpoint=f'{self._base_url}{OTLP_TRACES_PATH}',
            protocol='http/protobuf',
            headers=headers,
            certificate_path=self._ca_certificate,
            timeout_seconds=self._timeout_seconds,
            resource_attributes={},
            project_name=self._project_id or 'langfuse',
            ui_url=self._base_url,
            display_name=self.display_name,
            backend_id=self.id,
            isolate_env=True,
        )

    def prepare_exporter(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> ExporterPlan:
        """Создать HTTP OTLP exporter Langfuse."""
        del policy
        effective = replace(descriptor, protocol='http/protobuf', isolate_env=True)
        return ExporterPlan(
            exporter=build_otlp_exporter(effective, session=self._session),
            semantic_mapping=self.semantic_mapping(),
        )

    async def probe(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> None:
        """Langfuse не имеет отдельного обязательного health-probe в этом срезе."""
        del policy, descriptor

    async def close(self) -> None:
        """Освобождать ресурсы не требуется: exporter закрывает провайдер."""
        return

    def feedback_sink(self, *, config: Any | None = None) -> Any | None:
        """Вернуть Scores API sink при включённом feedback и заданном секрете."""
        del config
        if not self._feedback_enabled or not self._secret_key:
            return None
        from src.infrastructure.observability.langfuse_feedback import LangfuseFeedbackSink  # noqa: PLC0415 - ленивый импорт

        return LangfuseFeedbackSink(
            base_url=self._base_url,
            secret_key=self._secret_key,
            ca_certificate=self._ca_certificate,
        )


LangfuseObservabilityBackend = LangfuseBackend

__all__ = [
    'INGESTION_VERSION',
    'OTLP_BASE_PATH',
    'OTLP_TRACES_PATH',
    'LangfuseBackend',
    'LangfuseObservabilityBackend',
]
