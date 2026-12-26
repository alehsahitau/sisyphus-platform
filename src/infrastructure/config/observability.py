"""Нейтральная конфигурация наблюдаемости и совместимый конфиг трейсинга.

Новый слой наблюдаемости описывается `ObservabilityConfig`: общая политика
(включение, backend, приватность, батчи, flush) и типизированные секции
конкретных backend'ов. Секции читают только явные поля приложения с префиксом
`OBSERVABILITY_` и не подхватывают vendor-переменные автоматически.

`PhoenixTracingConfig` сохранён как совместимый Phoenix-адаптер: прежние
`PHOENIX_*`, `config/tracing.toml` и профильные оверлеи продолжают работать.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, ClassVar, Literal, Self
from urllib.parse import urlparse, urlunparse

from pydantic import AliasChoices, Field, SecretStr, field_validator

from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection, Environment
from src.infrastructure.config.env import resolve_env_value

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.agent_core.agent_tracing.policy import TracingPolicy

#: Протокол OTLP-экспорта.
type ExportProtocol = Literal['http/protobuf', 'grpc']

#: Поддерживаемые backend'ы наблюдаемости.
type ObservabilityBackendId = Literal['phoenix', 'langfuse', 'mlflow', 'opik']

#: Каноническая переменная проекта Phoenix и поддерживаемый алиас.
PHOENIX_PROJECT_ENV: str = 'PHOENIX_PROJECT'
PHOENIX_PROJECT_NAME_ENV: str = 'PHOENIX_PROJECT_NAME'

#: Переменные CA-сертификата: Phoenix-приоритет и стандартная OTLP.
PHOENIX_CA_CERTIFICATE_ENV: str = 'PHOENIX_CA_CERTIFICATE'
OTEL_CA_CERTIFICATE_ENV: str = 'OTEL_EXPORTER_OTLP_CERTIFICATE'

#: Имя основного источника CA для нейтрального resolver'а.
CA_PRIMARY_ENV: str = PHOENIX_CA_CERTIFICATE_ENV

#: Локальные хосты, для которых допустим HTTP и in-process autostart.
LOCAL_HOSTS: frozenset[str] = frozenset({'localhost', '127.0.0.1', '0.0.0.0', '::1'})  # noqa: S104 - allowlist локальных хостов, не bind

#: Совместимый логгер прежнего модуля настроек: фильтры оператора не меняются.
_log = logging.getLogger('src.agent_core.agent_tracing.settings')


def _project_env_values(env: Mapping[str, str]) -> tuple[str, str]:
    """Вернуть `(canonical, alias)` значения переменных проекта без пробелов."""
    canonical = env.get(PHOENIX_PROJECT_ENV, '')
    alias = env.get(PHOENIX_PROJECT_NAME_ENV, '')
    return (
        canonical.strip() if isinstance(canonical, str) else '',
        alias.strip() if isinstance(alias, str) else '',
    )


def _warn_project_conflict(canonical: str, alias: str) -> None:
    """Предупредить о расхождении canonical/alias без раскрытия секретов."""
    if canonical and alias and canonical != alias:
        _log.warning(
            'PHOENIX_PROJECT и PHOENIX_PROJECT_NAME заданы по-разному: используется PHOENIX_PROJECT',
            extra={'canonical': PHOENIX_PROJECT_ENV, 'alias': PHOENIX_PROJECT_NAME_ENV},
        )


def _clean_url(value: str) -> str:
    """Убрать пробелы и завершающий слэш у адреса."""
    return value.strip().rstrip('/')


def _clean_path(value: str) -> str:
    """Привести путь к виду `/segment` без завершающего слэша."""
    stripped = value.strip().rstrip('/')
    return stripped if stripped.startswith('/') else f'/{stripped}'


def _host_is_local(url: str) -> bool:
    """Вернуть `True`, если хост URL входит в локальный allowlist."""
    host = (urlparse(url).hostname or '').lower()
    return host in LOCAL_HOSTS


def _validate_http_endpoint(url: str, field_name: str) -> None:
    """Проверить, что адрес — HTTP(S)-URL с хостом."""
    parsed = urlparse(url)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
        raise ValueError(f'{field_name} должен быть http(s)-URL, получено {url!r}')


class PhoenixSection(ConfigSection):
    """Параметры Phoenix-коллектора в нейтральной конфигурации."""

    env_name_prefix: ClassVar[str] = 'OBSERVABILITY_PHOENIX__'

    collector_endpoint: str = 'http://localhost:6006'
    traces_path: str = '/v1/traces'
    health_path: str = '/healthz'
    protocol: ExportProtocol = 'http/protobuf'
    default_grpc_port: int = Field(default=4317, gt=0, le=65535)
    grpc_port: int | None = Field(default=None, gt=0, le=65535)
    project_name: str = 'sisyphus'
    api_key: SecretStr | None = None
    ca_certificate: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    autostart: bool = False
    autostart_port: int = Field(default=6006, gt=0, le=65535)
    feedback_annotations_enabled: bool = False

    @field_validator('collector_endpoint', mode='before')
    @classmethod
    def _strip_endpoint(cls, value: object) -> object:
        """Нормализовать адрес коллектора."""
        return _clean_url(value) if isinstance(value, str) else value

    @field_validator('traces_path', 'health_path', mode='before')
    @classmethod
    def _normalize_path(cls, value: object) -> object:
        """Нормализовать OTLP/health путь."""
        return _clean_path(value) if isinstance(value, str) else value

    @property
    def base_url(self) -> str:
        """Базовый HTTP/REST-адрес коллектора без пути OTLP."""
        return self.collector_endpoint.removesuffix(self.traces_path).rstrip('/')

    @property
    def effective_grpc_port(self) -> int:
        """Порт gRPC: явный либо порт по умолчанию."""
        return self.grpc_port if self.grpc_port is not None else self.default_grpc_port

    @property
    def grpc_url(self) -> str:
        """OTLP/gRPC-адрес: схема и хост из `base_url`, отдельный gRPC-порт."""
        parsed = urlparse(self.base_url)
        hostname = parsed.hostname or ''
        host = f'[{hostname}]' if ':' in hostname else hostname
        return urlunparse((parsed.scheme, f'{host}:{self.effective_grpc_port}', '', '', '', ''))

    @property
    def traces_url(self) -> str:
        """Эффективный адрес приёма OTLP-трейсов."""
        return self.grpc_url if self.protocol == 'grpc' else f'{self.base_url}{self.traces_path}'

    @property
    def health_url(self) -> str:
        """Адрес health-check коллектора."""
        return f'{self.base_url}{self.health_path}'


class LangfuseSection(ConfigSection):
    """Явные параметры Langfuse (только `OBSERVABILITY_LANGFUSE__*`)."""

    env_name_prefix: ClassVar[str] = 'OBSERVABILITY_LANGFUSE__'

    base_url: str = 'https://cloud.langfuse.com'
    project_id: str = ''
    public_key: str = ''
    secret_key: SecretStr | None = None
    ca_certificate: str | None = None
    feedback_enabled: bool = True
    timeout_seconds: float = Field(default=10.0, gt=0)

    @field_validator('base_url', mode='before')
    @classmethod
    def _strip_base_url(cls, value: object) -> object:
        """Убрать пробелы и завершающий слэш."""
        return _clean_url(value) if isinstance(value, str) else value

    @property
    def otlp_base_url(self) -> str:
        """Базовый OTLP-префикс Langfuse."""
        return f'{self.base_url}/api/public/otel'

    @property
    def traces_url(self) -> str:
        """Полный OTLP HTTP endpoint Langfuse."""
        return f'{self.otlp_base_url}/v1/traces'

    @property
    def scores_url(self) -> str:
        """Endpoint HTTP API оценок Langfuse."""
        return f'{self.base_url}/api/public/scores'

    @property
    def effective_project_id(self) -> str:
        """Идентификатор проекта для заголовка `langfuse-project-id`."""
        return (self.project_id or self.public_key).strip()


class MLflowSection(ConfigSection):
    """Явные параметры MLflow (только `OBSERVABILITY_MLFLOW__*`)."""

    env_name_prefix: ClassVar[str] = 'OBSERVABILITY_MLFLOW__'

    base_url: str = 'http://localhost:5000'
    experiment_id: str = ''
    workspace: str = ''
    api_key: SecretStr | None = None
    ca_certificate: str | None = None
    timeout_seconds: float = Field(default=10.0, gt=0)

    @field_validator('base_url', mode='before')
    @classmethod
    def _strip_base_url(cls, value: object) -> object:
        """Убрать пробелы и завершающий слэш."""
        return _clean_url(value) if isinstance(value, str) else value

    @property
    def traces_url(self) -> str:
        """Полный OTLP HTTP endpoint MLflow."""
        return f'{self.base_url}/v1/traces'


class OpikSection(ConfigSection):
    """Явные параметры Opik (только `OBSERVABILITY_OPIK__*`)."""

    env_name_prefix: ClassVar[str] = 'OBSERVABILITY_OPIK__'

    base_url: str = 'https://api.comet.com'
    api_key: SecretStr | None = None
    project_name: str = ''
    workspace: str = ''
    ca_certificate: str | None = None
    timeout_seconds: float = Field(default=10.0, gt=0)

    @field_validator('base_url', mode='before')
    @classmethod
    def _strip_base_url(cls, value: object) -> object:
        """Убрать пробелы и завершающий слэш."""
        return _clean_url(value) if isinstance(value, str) else value

    @property
    def traces_url(self) -> str:
        """Полный OTLP HTTP endpoint Opik."""
        return f'{self.base_url}/api/v1/private/otel/v1/traces'


class PhoenixTracingConfig(BaseAppConfig):
    """Совместимый конфиг трейсинга Phoenix.

    Сохраняет прежние поля, env-префикс `PHOENIX_`, `config/tracing.toml` и
    профильные оверлеи, а также canonical-приоритет `PHOENIX_PROJECT` над
    алиасом `PHOENIX_PROJECT_NAME`, инварианты production и производные
    endpoint-свойства.
    """

    model_config = BaseAppConfig.build_config(env_prefix='PHOENIX_', populate_by_name=True)

    config_files: ClassVar[tuple[str, ...]] = ('config/tracing.toml',)

    enabled: bool = True
    collector_endpoint: str = 'http://localhost:6006'
    traces_path: str = '/v1/traces'
    health_path: str = '/healthz'
    default_grpc_port: int = Field(default=4317, gt=0, le=65535)
    grpc_port: int | None = Field(default=None, gt=0, le=65535)
    local_hosts: frozenset[str] = frozenset({'localhost', '127.0.0.1', '0.0.0.0', '::1'})  # noqa: S104 - bind на localhost для dev-сервера
    project_name: str = Field(
        default='sisyphus',
        validation_alias=AliasChoices(PHOENIX_PROJECT_ENV, PHOENIX_PROJECT_NAME_ENV),
    )
    service_name: str = 'sisyphus'
    api_key: SecretStr | None = None
    ca_certificate: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    protocol: ExportProtocol = 'http/protobuf'
    batch: bool = True
    flush_timeout_ms: int = Field(default=5000, gt=0)
    batch_schedule_delay_ms: int = Field(default=5000, ge=100, le=600_000)
    periodic_flush_interval_ms: int = Field(default=0, ge=0)
    auto_instrument: bool = False
    instrument_langchain: bool = True
    probe: bool = True
    probe_timeout: float = Field(default=2.0, gt=0)
    readiness_attempts: int = Field(default=10, ge=1)
    autostart: bool = False
    autostart_port: int = Field(default=6006, gt=0, le=65535)
    port_env_var: str = 'PHOENIX_PORT'
    required: bool = False
    quiet_exporter_logs: bool = True
    exporter_loggers: tuple[str, ...] = ('opentelemetry.exporter.otlp', 'opentelemetry.sdk.trace.export')
    exporter_log_level: str = 'WARNING'
    capture_content: bool = False
    mask_spans: bool = True
    feedback_annotations_enabled: bool = False

    @field_validator('collector_endpoint', mode='before')
    @classmethod
    def _strip_endpoint(cls, value: object) -> object:
        """Убрать пробелы и завершающий слэш у адреса коллектора."""
        return _clean_url(value) if isinstance(value, str) else value

    @field_validator('traces_path', 'health_path', mode='before')
    @classmethod
    def _normalize_path(cls, value: object) -> object:
        """Привести путь к виду `/segment` без завершающего слэша."""
        return _clean_path(value) if isinstance(value, str) else value

    @classmethod
    def load(cls, **overrides: object) -> Self:
        """Загрузить конфиг, предупредив о конфликте canonical/alias проекта."""
        if not overrides:
            _warn_project_conflict(
                resolve_env_value(PHOENIX_PROJECT_ENV).strip(),
                resolve_env_value(PHOENIX_PROJECT_NAME_ENV).strip(),
            )
        return super().load(**overrides)

    @classmethod
    def from_env_mapping(
        cls,
        env: Mapping[str, str],
        *,
        app_env: Environment | str | None = None,
    ) -> Self:
        """Собрать конфиг из снимка env с canonical-приоритетом `PHOENIX_PROJECT`."""
        mapping = {str(key).strip().upper(): value for key, value in env.items()}
        canonical, alias = _project_env_values(mapping)
        _warn_project_conflict(canonical, alias)
        if canonical:
            mapping[PHOENIX_PROJECT_NAME_ENV] = canonical
        values: dict[str, object] = {}
        for field_name, field in cls.model_fields.items():
            if field_name == 'app_env':
                continue
            env_key = f'PHOENIX_{field_name}'.upper()
            values[field_name] = (
                mapping[env_key] if env_key in mapping else field.get_default(call_default_factory=True)
            )
        if app_env is not None:
            values['app_env'] = app_env
        else:
            raw_profile = str(mapping.get('APP_ENV', '')).strip()
            values['app_env'] = raw_profile or Environment.LOCAL.value
        return cls.model_validate(values)

    @property
    def base_url(self) -> str:
        """Базовый HTTP/REST URL Phoenix без пути OTLP."""
        return self.collector_endpoint.removesuffix(self.traces_path).rstrip('/')

    @property
    def effective_grpc_port(self) -> int:
        """Порт gRPC коллектора: явный либо порт по умолчанию."""
        return self.grpc_port if self.grpc_port is not None else self.default_grpc_port

    @property
    def grpc_url(self) -> str:
        """Эффективный OTLP/gRPC-адрес коллектора."""
        parsed = urlparse(self.base_url)
        hostname = parsed.hostname or ''
        host = f'[{hostname}]' if ':' in hostname else hostname
        return urlunparse((parsed.scheme, f'{host}:{self.effective_grpc_port}', '', '', '', ''))

    @property
    def traces_url(self) -> str:
        """Полный эффективный OTLP-адрес приёма трейсов."""
        if self.protocol == 'grpc':
            return self.grpc_url
        return f'{self.base_url}{self.traces_path}'

    @property
    def health_url(self) -> str:
        """Адрес health-check коллектора."""
        return f'{self.base_url}{self.health_path}'

    @property
    def is_local(self) -> bool:
        """Признак локального коллектора."""
        return _host_is_local(self.base_url)

    @property
    def exporter_log_level_value(self) -> int:
        """Числовой уровень для логгеров экспортёра."""
        resolved = logging.getLevelNamesMapping().get(self.exporter_log_level.strip().upper())
        if resolved is None:
            raise ValueError(f'Неизвестный уровень логирования: {self.exporter_log_level!r}')
        return resolved

    def check_invariants(self) -> None:
        """Проверить согласованность конфига трейсинга."""
        parsed = urlparse(self.base_url)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
            raise ValueError(f'collector_endpoint должен быть http(s)-URL, получено {self.collector_endpoint!r}')

        if self.autostart and not self.is_local:
            raise ValueError('autostart допустим только для локального коллектора')

        if not self.service_name.strip():
            raise ValueError('service_name не может быть пустым: спаны потеряют источник')

        _ = self.exporter_log_level_value

        if not self.is_production:
            return

        if self.autostart:
            raise ValueError('autostart запрещён в production: Phoenix должен быть отдельным сервисом')
        if not self.batch:
            raise ValueError('batch=False запрещён в production: синхронный экспорт бьёт по latency')
        if not self.mask_spans:
            raise ValueError('mask_spans=False запрещён в production: секреты и PII уедут в спаны Phoenix')
        if self.capture_content:
            raise ValueError(
                'capture_content=True запрещён в production: промпты и содержимое диалога уедут в спаны Phoenix'
            )
        if self.enabled and parsed.scheme != 'https' and not self.is_local:
            raise ValueError('в production внешний коллектор должен использовать https')

    def to_tracing_policy(self) -> TracingPolicy:
        """Преобразовать legacy-конфиг в нейтральную политику ядра."""
        from src.agent_core.agent_tracing.policy import TracingPolicy  # noqa: PLC0415 - разрыв цикла импорта

        return TracingPolicy(
            enabled=self.enabled,
            backend='phoenix',
            required=self.required,
            batch=self.batch,
            batch_schedule_delay_ms=self.batch_schedule_delay_ms,
            flush_timeout_ms=self.flush_timeout_ms,
            periodic_flush_interval_ms=self.periodic_flush_interval_ms,
            capture_content=self.capture_content,
            mask_spans=self.mask_spans,
            auto_instrument=self.auto_instrument,
            instrument_langchain=self.instrument_langchain,
            quiet_exporter_logs=self.quiet_exporter_logs,
            exporter_loggers=self.exporter_loggers,
            exporter_log_level=self.exporter_log_level,
            probe=self.probe,
            probe_timeout=self.probe_timeout,
            readiness_attempts=self.readiness_attempts,
            service_name=self.service_name,
            project_name=self.project_name,
            endpoint=self.traces_url,
            ui_url=self.base_url,
        )

    def to_tracing_setup(self) -> tuple[TracingPolicy, object]:
        """Собрать нейтральную политику и Phoenix-адаптер для ядра."""
        from src.infrastructure.observability.phoenix_backend import PhoenixBackend  # noqa: PLC0415 - ленивый адаптер

        return self.to_tracing_policy(), PhoenixBackend(self)


class ObservabilityConfig(BaseAppConfig):
    """Нейтральная конфигурация наблюдаемости с секциями backend'ов."""

    model_config = BaseAppConfig.build_config(env_prefix='OBSERVABILITY_')
    config_files: ClassVar[tuple[str, ...]] = ()

    enabled: bool = True
    backend: ObservabilityBackendId = 'phoenix'
    required: bool = False
    batch: bool = True
    batch_schedule_delay_ms: int = Field(default=5000, ge=100, le=600_000)
    flush_timeout_ms: int = Field(default=5000, gt=0)
    periodic_flush_interval_ms: int = Field(default=0, ge=0)
    capture_content: bool = False
    mask_spans: bool = True
    auto_instrument: bool = False
    instrument_langchain: bool = True
    quiet_exporter_logs: bool = True
    exporter_loggers: tuple[str, ...] = ('opentelemetry.exporter.otlp', 'opentelemetry.sdk.trace.export')
    exporter_log_level: str = 'WARNING'
    probe: bool = True
    probe_timeout: float = Field(default=2.0, gt=0)
    readiness_attempts: int = Field(default=10, ge=1)
    service_name: str = 'sisyphus'

    phoenix: PhoenixSection = Field(default_factory=PhoenixSection)
    langfuse: LangfuseSection = Field(default_factory=LangfuseSection)
    mlflow: MLflowSection = Field(default_factory=MLflowSection)
    opik: OpikSection = Field(default_factory=OpikSection)

    def check_invariants(self) -> None:  # noqa: C901, PLR0912 - явные production-инварианты по backend'ам
        """Проверить приватность, endpoint'ы и production-политику."""
        if not self.service_name.strip():
            raise ValueError('service_name не может быть пустым: спаны потеряют источник')
        if logging.getLevelNamesMapping().get(self.exporter_log_level.strip().upper()) is None:
            raise ValueError(f'Неизвестный уровень логирования: {self.exporter_log_level!r}')

        if self.is_production:
            if not self.batch:
                raise ValueError('batch=False запрещён в production: синхронный экспорт бьёт по latency')
            if not self.mask_spans:
                raise ValueError('mask_spans=False запрещён в production: секреты и PII уедут в спаны')
            if self.capture_content:
                raise ValueError(
                    'capture_content=True запрещён в production: промпты и содержимое диалога уедут в спаны'
                )

        if self.backend == 'phoenix':
            section = self.phoenix
            _validate_http_endpoint(section.base_url, 'phoenix.collector_endpoint')
            if section.autostart and not _host_is_local(section.base_url):
                raise ValueError('phoenix.autostart допустим только для локального коллектора')
            if self.is_production:
                if section.autostart:
                    raise ValueError('phoenix.autostart запрещён в production')
                if (
                    self.enabled
                    and urlparse(section.base_url).scheme != 'https'
                    and not _host_is_local(section.base_url)
                ):
                    raise ValueError('в production внешний Phoenix должен использовать https')
            return

        if self.backend == 'langfuse':
            section_lf = self.langfuse
            endpoint = section_lf.base_url
            field_name = 'langfuse.base_url'
        elif self.backend == 'mlflow':
            endpoint = self.mlflow.base_url
            field_name = 'mlflow.base_url'
        else:
            endpoint = self.opik.base_url
            field_name = 'opik.base_url'
        _validate_http_endpoint(endpoint, field_name)
        if (
            self.is_production
            and self.enabled
            and urlparse(endpoint).scheme != 'https'
            and not _host_is_local(endpoint)
        ):
            raise ValueError(f'в production {field_name} должен использовать https')

    def phoenix_compat(self) -> PhoenixTracingConfig:
        """Собрать совместимый Phoenix-конфиг из секции."""
        section = self.phoenix
        return PhoenixTracingConfig(
            enabled=self.enabled,
            collector_endpoint=section.collector_endpoint,
            traces_path=section.traces_path,
            health_path=section.health_path,
            protocol=section.protocol,
            default_grpc_port=section.default_grpc_port,
            grpc_port=section.grpc_port,
            project_name=section.project_name,
            service_name=self.service_name,
            api_key=section.api_key,
            ca_certificate=section.ca_certificate,
            headers=section.headers,
            batch=self.batch,
            flush_timeout_ms=self.flush_timeout_ms,
            batch_schedule_delay_ms=self.batch_schedule_delay_ms,
            periodic_flush_interval_ms=self.periodic_flush_interval_ms,
            auto_instrument=self.auto_instrument,
            instrument_langchain=self.instrument_langchain,
            probe=self.probe,
            probe_timeout=self.probe_timeout,
            readiness_attempts=self.readiness_attempts,
            autostart=section.autostart,
            autostart_port=section.autostart_port,
            required=self.required,
            quiet_exporter_logs=self.quiet_exporter_logs,
            exporter_loggers=self.exporter_loggers,
            exporter_log_level=self.exporter_log_level,
            capture_content=self.capture_content,
            mask_spans=self.mask_spans,
            feedback_annotations_enabled=section.feedback_annotations_enabled,
            app_env=self.app_env,
        )

    def to_tracing_policy(self) -> TracingPolicy:
        """Преобразовать нейтральный конфиг в политику ядра."""
        from src.agent_core.agent_tracing.policy import TracingPolicy  # noqa: PLC0415 - разрыв цикла импорта

        project_name = ''
        endpoint = ''
        ui_url: str | None = None
        if self.backend == 'phoenix':
            project_name = self.phoenix.project_name
            endpoint = self.phoenix.traces_url
            ui_url = self.phoenix.base_url
        return TracingPolicy(
            enabled=self.enabled,
            backend=self.backend,
            required=self.required,
            batch=self.batch,
            batch_schedule_delay_ms=self.batch_schedule_delay_ms,
            flush_timeout_ms=self.flush_timeout_ms,
            periodic_flush_interval_ms=self.periodic_flush_interval_ms,
            capture_content=self.capture_content,
            mask_spans=self.mask_spans,
            auto_instrument=self.auto_instrument,
            instrument_langchain=self.instrument_langchain,
            quiet_exporter_logs=self.quiet_exporter_logs,
            exporter_loggers=self.exporter_loggers,
            exporter_log_level=self.exporter_log_level,
            probe=self.probe,
            probe_timeout=self.probe_timeout,
            readiness_attempts=self.readiness_attempts,
            service_name=self.service_name,
            project_name=project_name,
            endpoint=endpoint,
            ui_url=ui_url,
        )

    def to_tracing_setup(self) -> tuple[TracingPolicy, object]:
        """Собрать политику и backend через ленивую фабрику."""
        from src.infrastructure.observability.registry import get_backend  # noqa: PLC0415 - ленивый импорт адаптера

        policy = self.to_tracing_policy()
        backend_config: object = self.phoenix_compat() if self.backend == 'phoenix' else self
        return policy, get_backend(self.backend, config=backend_config)


#: Совместимые имена секций.
MlflowSection = MLflowSection

__all__ = [
    'CA_PRIMARY_ENV',
    'LOCAL_HOSTS',
    'OTEL_CA_CERTIFICATE_ENV',
    'PHOENIX_CA_CERTIFICATE_ENV',
    'PHOENIX_PROJECT_ENV',
    'PHOENIX_PROJECT_NAME_ENV',
    'ExportProtocol',
    'LangfuseSection',
    'MLflowSection',
    'MlflowSection',
    'ObservabilityBackendId',
    'ObservabilityConfig',
    'OpikSection',
    'PhoenixSection',
    'PhoenixTracingConfig',
]
