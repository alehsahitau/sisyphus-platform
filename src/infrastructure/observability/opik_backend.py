"""Opik adapter: OTLP HTTP `/api/v1/private/otel/v1/traces`."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from pydantic import SecretStr

from src.agent_core.agent_tracing.policy import ExporterDescriptor, ExporterPlan, TracingPolicy
from src.infrastructure.observability.otlp import build_otlp_exporter
from src.infrastructure.observability.spi import BackendCapabilities, BaseObservabilityBackend, extract_section

OPIK_TRACES_PATH = '/api/v1/private/otel/v1/traces'
OPIK_FEEDBACK_DISABLED_REASON = 'trace_id_mapping_unconfirmed'


def _secret_value(value: SecretStr | str | None) -> str:
    """Вернуть строковое значение секрета либо пустую строку."""
    if value is None:
        return ''
    if isinstance(value, SecretStr):
        return value.get_secret_value().strip()
    return str(value).strip()


class OpikBackend(BaseObservabilityBackend):
    """Backend Opik: HTTP OTLP, raw Authorization и project/workspace headers."""

    id = 'opik'
    display_name = 'Opik'
    capabilities = BackendCapabilities(
        spans=True,
        feedback=False,
        feedback_reason=OPIK_FEEDBACK_DISABLED_REASON,
        trace_lookup=False,
    )

    def __init__(
        self,
        config: Any | None = None,
        *,
        base_url: str | None = None,
        api_key: SecretStr | str | None = None,
        project_name: str | None = None,
        workspace: str | None = None,
        ca_certificate: str | None = None,
        timeout_seconds: float | None = None,
        session: Any = None,
    ) -> None:
        """Принять нейтральный конфиг/секцию и явные override-поля."""
        _, section = extract_section(config, 'opik')
        super().__init__(config)
        resolved_base = base_url if base_url is not None else getattr(section, 'base_url', 'https://api.comet.com')
        self._base_url = str(resolved_base).strip().rstrip('/')
        resolved_key = api_key if api_key is not None else getattr(section, 'api_key', None)
        self._api_key = _secret_value(resolved_key)
        self._project_name = str(
            project_name if project_name is not None else getattr(section, 'project_name', '')
        ).strip()
        self._workspace = str(workspace if workspace is not None else getattr(section, 'workspace', '')).strip()
        self._ca_certificate = (
            ca_certificate if ca_certificate is not None else getattr(section, 'ca_certificate', None)
        )
        resolved_timeout = timeout_seconds if timeout_seconds is not None else getattr(section, 'timeout_seconds', 10.0)
        self._timeout_seconds = float(resolved_timeout)
        self._session = session

    def describe_exporter(self, policy: TracingPolicy) -> ExporterDescriptor:
        """Описать OTLP HTTP endpoint и заголовки Opik (Authorization без Bearer)."""
        del policy
        headers: dict[str, str] = {}
        if self._api_key:
            headers['Authorization'] = self._api_key
        if self._project_name:
            headers['projectName'] = self._project_name
        if self._workspace:
            headers['Comet-Workspace'] = self._workspace
        return ExporterDescriptor(
            endpoint=f'{self._base_url}{OPIK_TRACES_PATH}',
            protocol='http/protobuf',
            headers=headers,
            certificate_path=self._ca_certificate,
            timeout_seconds=self._timeout_seconds,
            resource_attributes={},
            project_name=self._project_name or 'opik',
            ui_url=self._base_url,
            display_name=self.display_name,
            backend_id=self.id,
            isolate_env=True,
        )

    def prepare_exporter(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> ExporterPlan:
        """Создать HTTP OTLP exporter Opik."""
        del policy
        effective = replace(descriptor, protocol='http/protobuf', isolate_env=True)
        return ExporterPlan(
            exporter=build_otlp_exporter(effective, session=self._session),
            semantic_mapping=self.semantic_mapping(),
        )

    async def probe(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> None:
        """Отдельный health-probe Opik в этом срезе не выполняется."""
        del policy, descriptor

    async def close(self) -> None:
        """Освобождать ресурсы не требуется: exporter закрывает провайдер."""
        return

    def feedback_sink(self, *, config: Any | None = None) -> None:
        """Feedback выключен: маппинг trace_id на API Opik не подтверждён."""
        del config


OpikObservabilityBackend = OpikBackend

__all__ = [
    'OPIK_FEEDBACK_DISABLED_REASON',
    'OPIK_TRACES_PATH',
    'OpikBackend',
    'OpikObservabilityBackend',
]
