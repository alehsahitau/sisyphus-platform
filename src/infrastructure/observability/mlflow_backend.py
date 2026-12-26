"""MLflow adapter: OTLP HTTP `/v1/traces` без тяжёлого SDK."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from pydantic import SecretStr

from src.agent_core.agent_tracing.policy import ExporterDescriptor, ExporterPlan, TracingPolicy
from src.infrastructure.observability.otlp import build_otlp_exporter
from src.infrastructure.observability.spi import BackendCapabilities, BaseObservabilityBackend, extract_section

MLFLOW_FEEDBACK_DISABLED_REASON = 'native_feedback_requires_mlflow_sdk'


def _secret_value(value: SecretStr | str | None) -> str:
    """Вернуть строковое значение секрета либо пустую строку."""
    if value is None:
        return ''
    if isinstance(value, SecretStr):
        return value.get_secret_value().strip()
    return str(value).strip()


class MLflowBackend(BaseObservabilityBackend):
    """Backend MLflow: OTLP HTTP и заголовки эксперимента/workspace."""

    id = 'mlflow'
    display_name = 'MLflow'
    capabilities = BackendCapabilities(
        spans=True,
        feedback=False,
        feedback_reason=MLFLOW_FEEDBACK_DISABLED_REASON,
        trace_lookup=False,
    )

    def __init__(
        self,
        config: Any | None = None,
        *,
        base_url: str | None = None,
        experiment_id: str | None = None,
        workspace: str | None = None,
        api_key: SecretStr | str | None = None,
        ca_certificate: str | None = None,
        timeout_seconds: float | None = None,
        session: Any = None,
    ) -> None:
        """Принять нейтральный конфиг/секцию и явные override-поля."""
        _, section = extract_section(config, 'mlflow')
        super().__init__(config)
        resolved_base = base_url if base_url is not None else getattr(section, 'base_url', 'http://localhost:5000')
        self._base_url = str(resolved_base).strip().rstrip('/')
        self._experiment_id = str(
            experiment_id if experiment_id is not None else getattr(section, 'experiment_id', '')
        ).strip()
        self._workspace = str(workspace if workspace is not None else getattr(section, 'workspace', '')).strip()
        resolved_key = api_key if api_key is not None else getattr(section, 'api_key', None)
        self._api_key = _secret_value(resolved_key)
        self._ca_certificate = (
            ca_certificate if ca_certificate is not None else getattr(section, 'ca_certificate', None)
        )
        resolved_timeout = timeout_seconds if timeout_seconds is not None else getattr(section, 'timeout_seconds', 10.0)
        self._timeout_seconds = float(resolved_timeout)
        self._session = session

    def describe_exporter(self, policy: TracingPolicy) -> ExporterDescriptor:
        """Описать OTLP HTTP endpoint и заголовки MLflow."""
        del policy
        headers: dict[str, str] = {}
        if self._experiment_id:
            headers['x-mlflow-experiment-id'] = self._experiment_id
        if self._workspace:
            headers['x-mlflow-workspace'] = self._workspace
        if self._api_key:
            headers['Authorization'] = f'Bearer {self._api_key}'
        return ExporterDescriptor(
            endpoint=f'{self._base_url}/v1/traces',
            protocol='http/protobuf',
            headers=headers,
            certificate_path=self._ca_certificate,
            timeout_seconds=self._timeout_seconds,
            resource_attributes={},
            project_name=self._experiment_id or 'mlflow',
            ui_url=self._base_url,
            display_name=self.display_name,
            backend_id=self.id,
            isolate_env=True,
        )

    def prepare_exporter(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> ExporterPlan:
        """Создать HTTP OTLP exporter MLflow."""
        del policy
        effective = replace(descriptor, protocol='http/protobuf', isolate_env=True)
        return ExporterPlan(
            exporter=build_otlp_exporter(effective, session=self._session),
            semantic_mapping=self.semantic_mapping(),
        )

    async def probe(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> None:
        """Отдельный health-probe MLflow в этом срезе не выполняется."""
        del policy, descriptor

    async def close(self) -> None:
        """Освобождать ресурсы не требуется: exporter закрывает провайдер."""
        return

    def feedback_sink(self, *, config: Any | None = None) -> None:
        """Feedback намеренно выключен: native API требует тяжёлый SDK."""
        del config


MLflowObservabilityBackend = MLflowBackend

__all__ = [
    'MLFLOW_FEEDBACK_DISABLED_REASON',
    'MLflowBackend',
    'MLflowObservabilityBackend',
]
