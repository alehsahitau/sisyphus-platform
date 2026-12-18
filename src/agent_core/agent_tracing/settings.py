"""Конфигурация трейсинга на Arize Phoenix.

Слой строится на OpenTelemetry: `phoenix.otel.register()` создаёт tracer provider
с OTLP-экспортёром, а `openinference-instrumentation-langchain` перехватывает
callbacks LangChain/LangGraph — отдельный `CallbackHandler` в код агента
прокидывать не нужно.

Главный сценарий, под который спроектирован модуль: **инстанс Phoenix не
поднят**. Перед регистрацией провайдера выполняется дешёвая проверка
`GET /healthz`; если коллектора нет, трейсинг остаётся выключенным, а приложение
работает без спанов и без потока ошибок экспортёра в логах. Поведение
управляется тремя флагами:

    * `probe` — проверять доступность перед регистрацией (по умолчанию да);
    * `autostart` — поднять локальный in-process Phoenix, если его нет
      (нужен пакет `arize-phoenix`, только для локального профиля);
    * `required` — падать вместо тихой деградации (осмысленно в prod).

Все значения слоя живут в `config/tracing.toml`: пути OTLP и health-check,
порт gRPC, список локальных хостов, логгеры экспортёра, таймаут дожатия буфера,
период фонового экспорта батча.
Имена полей совпадают с официальными переменными окружения Phoenix, поэтому
префикс `PHOENIX_` даёт совместимые ключи:

    PHOENIX_ENABLED=true
    PHOENIX_COLLECTOR_ENDPOINT=http://localhost:6006
    PHOENIX_PROJECT_NAME=sisyphus
    PHOENIX_API_KEY=...
    PHOENIX_AUTOSTART=true

Example:
    ```python
    from src.agent_core.agent_tracing import setup_tracing

    handle = await setup_tracing()
    if not handle.enabled:
        ...  # приложение продолжает работать без трейсинга
    ```
"""

from __future__ import annotations

import logging
from typing import ClassVar, Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator

from src.infrastructure.config.app_config import BaseAppConfig

#: Протокол экспорта: HTTP/protobuf на порт 6006 либо gRPC.
type ExportProtocol = Literal['http/protobuf', 'grpc']


class PhoenixTracingConfig(BaseAppConfig):
    """Конфиг трейсинга Arize Phoenix.

    Attributes:
        enabled: Главный выключатель слоя трейсинга.
        collector_endpoint: Базовый URL Phoenix (`http://host:6006`) либо полный
            OTLP-адрес; `traces_path` добавляется автоматически.
        traces_path: Путь приёма OTLP-трейсов.
        health_path: Путь health-check коллектора.
        default_grpc_port: Порт gRPC-коллектора, если его нет в `collector_endpoint`.
        local_hosts: Хосты, которые считаются локальными для `autostart`.
        project_name: Проект Phoenix, в который складываются трейсы.
        service_name: `service.name` в спанах: `sisyphus-worker`,
            `sisyphus-memory-worker`. Роль задаёт стенд (`PHOENIX_SERVICE_NAME`),
            процесс её не угадывает.
        api_key: Ключ для self-hosted инстанса с включённой аутентификацией.
        ca_certificate: Путь к CA-сертификату TLS-прокси коллектора.
        headers: Дополнительные заголовки OTLP-запросов.
        protocol: Протокол экспорта (`http/protobuf` или `grpc`).
        batch: Пакетная отправка спанов. Держите `True`: `SimpleSpanProcessor`
            экспортирует синхронно на закрытии каждого спана и добавляет latency
            в горячий путь агента.
        flush_timeout_ms: Таймаут дожатия буфера спанов при остановке.
        batch_schedule_delay_ms: Период фонового экспорта батча спанов: спан
            появляется в коллекторе не позже чем через этот интервал.
            `5000` — дефолт OTel SDK; большее значение отправляет реже и
            задерживает разбор инцидентов.
        periodic_flush_interval_ms: Период принудительного flush в отдельном
            потоке; `0` — таймер выключен (штатный путь — `BatchSpanProcessor`).
        auto_instrument: Инструментировать все установленные OpenInference-пакеты.
            По умолчанию выключено — LangChain инструментируется явно.
        instrument_langchain: Включать инструментатор LangChain/LangGraph.
        probe: Проверять доступность коллектора перед регистрацией провайдера.
        probe_timeout: Таймаут проверки в секундах.
        readiness_attempts: Число проверок готовности после локального запуска.
        autostart: Поднять локальный in-process Phoenix, если коллектор
            недоступен. Требует пакет `arize-phoenix`.
        autostart_port: Порт для локально поднимаемого Phoenix.
        port_env_var: Переменная окружения, которой Phoenix задаёт порт при
            локальном запуске (параметр `port` в `launch_app` deprecated).
        required: Падать с `CollectorUnavailableError` вместо тихой деградации.
        quiet_exporter_logs: Приглушить логи OTLP-экспортёра, если коллектор
            отвалится в рантайме.
        exporter_loggers: Логгеры экспортёра, которым поднимается порог.
        exporter_log_level: Уровень, ниже которого сообщения экспортёра подавляются.
        capture_content: Писать в спаны тексты промптов и ответов. По умолчанию выключено:
            спаны не должны содержать промпты/ответы. Включайте осознанно для отладки.
            если в диалогах есть персональные данные.
        mask_spans: Маскировать ли строковые атрибуты спанов через `Masker`
            (`src/infrastructure/masking`) перед отправкой в Phoenix.
        feedback_annotations_enabled: Opt-in отправка оценок ответов в Phoenix
            как HUMAN-аннотаций по `trace_id` запуска. Работает только при
            `enabled=True`; выключена по умолчанию.
    """

    model_config = BaseAppConfig.build_config(env_prefix='PHOENIX_')

    config_files: ClassVar[tuple[str, ...]] = ('config/tracing.toml',)

    enabled: bool = True
    collector_endpoint: str = 'http://localhost:6006'
    traces_path: str = '/v1/traces'
    health_path: str = '/healthz'
    default_grpc_port: int = Field(default=4317, gt=0, le=65535)
    local_hosts: frozenset[str] = frozenset({'localhost', '127.0.0.1', '0.0.0.0', '::1'})  # noqa: S104 - bind на localhost для dev-сервера
    project_name: str = 'sisyphus'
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
        """Убрать пробелы и завершающий слэш у адреса коллектора.

        Args:
            value: Сырое значение из источника конфигурации.

        Returns:
            Нормализованный адрес либо исходное значение.
        """
        return value.strip().rstrip('/') if isinstance(value, str) else value

    @field_validator('traces_path', 'health_path', mode='before')
    @classmethod
    def _normalize_path(cls, value: object) -> object:
        """Привести путь к виду `/segment` без завершающего слэша.

        Args:
            value: Сырое значение из источника конфигурации.

        Returns:
            Нормализованный путь либо исходное значение.
        """
        if not isinstance(value, str):
            return value
        stripped = value.strip().rstrip('/')
        return stripped if stripped.startswith('/') else f'/{stripped}'

    @property
    def base_url(self) -> str:
        """Базовый URL Phoenix без пути OTLP.

        Returns:
            Адрес вида `http://host:6006`, пригодный для health-check и ссылки на UI.
        """
        return self.collector_endpoint.removesuffix(self.traces_path).rstrip('/')

    @property
    def traces_url(self) -> str:
        """Полный OTLP-адрес приёма трейсов.

        Returns:
            Для `http/protobuf` — `<base_url><traces_path>`; для gRPC — базовый адрес,
            так как gRPC-экспортёр путь не использует.
        """
        if self.protocol == 'grpc':
            return self.base_url
        return f'{self.base_url}{self.traces_path}'

    @property
    def health_url(self) -> str:
        """Адрес health-check коллектора.

        Returns:
            Полный URL `<base_url><health_path>`.
        """
        return f'{self.base_url}{self.health_path}'

    @property
    def is_local(self) -> bool:
        """Признак локального коллектора.

        Returns:
            `True`, если хост коллектора перечислен в `local_hosts`.
        """
        host = urlparse(self.base_url).hostname or ''
        return host in self.local_hosts

    @property
    def exporter_log_level_value(self) -> int:
        """Числовой уровень для логгеров экспортёра.

        Returns:
            Числовое значение `exporter_log_level`.

        Raises:
            ValueError: Если имя уровня не распознано.
        """
        resolved = logging.getLevelNamesMapping().get(self.exporter_log_level.strip().upper())
        if resolved is None:
            raise ValueError(f'Неизвестный уровень логирования: {self.exporter_log_level!r}')
        return resolved

    def check_invariants(self) -> None:
        """Проверить согласованность конфига трейсинга.

        Raises:
            ValueError: Если адрес коллектора некорректен, `autostart` включён для
                удалённого инстанса, уровень логгеров экспортёра не распознан либо
                в production выбраны небезопасные опции.
        """
        parsed = urlparse(self.base_url)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
            raise ValueError(f'collector_endpoint должен быть http(s)-URL, получено {self.collector_endpoint!r}')

        if self.autostart and not self.is_local:
            raise ValueError('autostart допустим только для локального коллектора')

        if not self.service_name.strip():
            raise ValueError('service_name не может быть пустым: спаны потеряют источник')

        # Валидируем уровень здесь: свойство читается уже в рантайме остановки.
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
