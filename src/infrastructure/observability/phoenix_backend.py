"""Phoenix adapter: OTLP HTTP/gRPC, CA/auth, probe и feedback-аннотации."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from src.agent_core.agent_tracing.ca import resolve_ca_certificate
from src.agent_core.agent_tracing.collector import CollectorHealth, check_collector
from src.agent_core.agent_tracing.errors import TracingError, TracingNotInstalledError
from src.agent_core.agent_tracing.policy import ExporterDescriptor, ExporterPlan, TracingPolicy
from src.infrastructure.config.observability import ObservabilityConfig, PhoenixTracingConfig
from src.infrastructure.logging import get_logger
from src.infrastructure.observability.otlp import build_otlp_exporter
from src.infrastructure.observability.phoenix_collector import (
    close_local_collector,
    launch_local_collector,
    local_session_url,
)
from src.infrastructure.observability.spi import BackendCapabilities, BaseObservabilityBackend

_log = get_logger(__name__)


class PhoenixBackend(BaseObservabilityBackend):
    """Совместимый Phoenix adapter поверх нейтрального ядра трейсинга."""

    id = 'phoenix'
    display_name = 'Phoenix'
    capabilities = BackendCapabilities(spans=True, feedback=True, trace_lookup=True)

    def __init__(self, config: Any | None = None, *, session: Any = None) -> None:
        """Принять legacy-конфиг Phoenix или нейтральную конфигурацию."""
        resolved = _as_phoenix_config(config)
        super().__init__(resolved)
        self.config: PhoenixTracingConfig = resolved
        self._session = session

    @property
    def ui_url(self) -> str:
        """URL UI: локально поднятая сессия либо базовый адрес коллектора."""
        return local_session_url() or self.config.base_url

    def autostart_hint(self, policy: TracingPolicy) -> str:
        """Подсказать оператору, как поднять недоступный коллектор."""
        del policy
        if not self.config.is_local:
            return 'проверьте доступность удалённого Phoenix и PHOENIX_COLLECTOR_ENDPOINT'
        return 'запустите `docker compose up phoenix` либо включите PHOENIX_AUTOSTART=true'

    def describe_exporter(self, policy: TracingPolicy) -> ExporterDescriptor:
        """Описать OTLP-назначение Phoenix; конфликт CA всплывает при подготовке."""
        del policy
        resolution = resolve_ca_certificate(self.config.ca_certificate)
        certificate_path = None if resolution.error is not None else resolution.path
        headers = dict(self.config.headers)
        api_key = self.config.api_key.get_secret_value().strip() if self.config.api_key is not None else ''
        if api_key:
            headers['authorization'] = f'Bearer {api_key}'
        return ExporterDescriptor(
            endpoint=self.config.traces_url,
            protocol=self.config.protocol,
            headers=headers,
            certificate_path=certificate_path,
            resource_attributes={'project.name': self.config.project_name},
            project_name=self.config.project_name,
            ui_url=self.config.base_url,
            display_name=self.display_name,
            backend_id=self.id,
            isolate_env=False,
        )

    async def probe(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> CollectorHealth:
        """Проверить коллектор Phoenix и при необходимости поднять локальный in-process."""
        del descriptor
        health = await check_collector(self.config)
        if health.available or not self.config.autostart:
            return health
        _log.info('коллектор не найден, поднимаем локальный Phoenix', extra={'port': self.config.autostart_port})
        try:
            return await launch_local_collector(self.config)
        except TracingNotInstalledError as exc:
            if self.config.required or policy.required:
                _log.error(
                    'пакет arize-phoenix не установлен: локальный коллектор не запущен',
                    extra={'package': exc.package, 'autostart': True},
                )
                raise
            _log.warning(
                'локальный запуск Phoenix невозможен: пакет не установлен',
                extra={'package': exc.package},
            )
            return CollectorHealth(endpoint=health.endpoint, available=False, detail=str(exc))

    def prepare_exporter(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> ExporterPlan:
        """Создать OTLP exporter Phoenix с разрешённым CA и заголовками."""
        del policy
        resolution = resolve_ca_certificate(self.config.ca_certificate)
        if resolution.error is not None:
            raise TracingError(resolution.detail or f'CA-сертификат Phoenix: {resolution.error}')
        effective = descriptor
        if resolution.path != descriptor.certificate_path:
            effective = replace(descriptor, certificate_path=resolution.path)
        exporter = build_otlp_exporter(effective, session=self._session)
        return ExporterPlan(exporter=exporter, semantic_mapping=self.semantic_mapping())

    async def close(self) -> None:
        """Закрыть локально поднятую сессию Phoenix, если она была запущена."""
        await close_local_collector()

    def feedback_sink(self, *, config: Any | None = None) -> Any | None:
        """Вернуть Phoenix annotator только при opt-in флаге."""
        del config
        if not (self.config.enabled and self.config.feedback_annotations_enabled):
            return None
        from src.infrastructure.observability.phoenix_annotations import PhoenixFeedbackAnnotator  # noqa: PLC0415 - ленивый импорт

        return PhoenixFeedbackAnnotator(config=self.config)


def _as_phoenix_config(config: Any) -> PhoenixTracingConfig:
    """Привести поддерживаемый вход адаптера к `PhoenixTracingConfig`."""
    if isinstance(config, PhoenixTracingConfig):
        return config
    if isinstance(config, ObservabilityConfig):
        return config.phoenix_compat()
    if config is None:
        from src.infrastructure.observability.config_resolution import resolve_observability_config  # noqa: PLC0415 - ленивый импорт

        return resolve_observability_config().phoenix_compat()
    converter = getattr(config, 'phoenix_compat', None)
    if callable(converter):
        converted = converter()
        if isinstance(converted, PhoenixTracingConfig):
            return converted
    return ObservabilityConfig(phoenix=config).phoenix_compat()


PhoenixObservabilityBackend = PhoenixBackend

__all__ = ['PhoenixBackend', 'PhoenixObservabilityBackend']
