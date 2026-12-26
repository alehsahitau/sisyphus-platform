# src/agent_core/agent_tracing — нейтральное ядро трейсинга и backend-адаптеры

Ядро трейсинга на OpenTelemetry / OpenInference не знает конкретных vendor SDK:
оно владеет жизненным циклом `TracerProvider`, batch-процессором,
инструментацией LangChain/LangGraph, контекстом/W3C propagation, flush/shutdown
и обязательным masking pipeline. Конкретный backend подключает composition root
через адаптер из `src/infrastructure/observability/`.

```text
agent_tracing/
├── policy.py          # TracingPolicy, ExporterDescriptor, ExporterPlan, TracingBackend
├── tracing.py         # setup_tracing / shutdown_tracing / flush_tracing / TracingHandle
├── masking.py         # MaskingSpanExporter, SemanticMappingSpanExporter, mask_readable_span
├── context.py         # trace_context(), run_span_context(), current_trace_id(), current_traceparent()
├── collector.py       # CollectorHealth, probe HTTP health / TCP gRPC
├── ca.py              # единый resolver CA (основная переменная -> OTEL_EXPORTER_OTLP_CERTIFICATE)
├── provider_bridge.py # совместимый мост глобального OTel API к активному provider'у слоя
├── lifecycle.py       # flush-таймер, приглушение логов и закрытие provider/backend
├── errors.py          # CollectorUnavailableError / TracingNotInstalledError / TracingError
├── settings.py        # совместимый фасад PhoenixTracingConfig
└── __init__.py        # публичный API и регистрация legacy-загрузчика
```

Vendor-специфичные вещи вынесены в `src/infrastructure/observability/` и
`src/infrastructure/config/observability.py`. Совместимые фасады сохраняют
прежние импорты (`PhoenixTracingConfig`, `resolve_ca_certificate`,
`check_collector`, публичные функции трейсинга) на переходный период.

## Жизненный цикл

1. `setup_tracing(config=None, *, force=False, backend=None)` идемпотентно
   настраивает процесс. Вход — нейтральная `TracingPolicy` + backend-адаптер,
   объект с `to_tracing_setup()` либо совместимый конфиг. При `config=None`
   используется зарегистрированный совместимый загрузчик (legacy Phoenix-конфиг).
   Повторный вызов с `force=True` сначала останавливает старый handle.
2. Ядро спрашивает у адаптера `describe_exporter(policy)` (endpoint, протокол,
   заголовки, CA-путь, resource attributes, отображаемые имя/UI) и при
   `policy.probe=True` вызывает `probe(...)`. Недоступный коллектор при
   `required=False` даёт выключенный handle и `ERROR`; при `required=True` —
   `FATAL` и `CollectorUnavailableError`.
3. `prepare_exporter(...)` возвращает `ExporterPlan(exporter, semantic_mapping)`.
   Ядро **всегда** оборачивает exporter: при `mask_spans=True` — в
   `MaskingSpanExporter(mapper)`; при `mask_spans=False` semantic mapping всё
   равно выполняется перед экспортом (`SemanticMappingSpanExporter`). Адаптер не
   может вернуть необёрнутый exporter при включённом маскировании. Ошибка
   mapping или маскирования отменяет экспорт (fail-closed).
4. Создаётся единственный `TracerProvider` (OpenInference-обёртка с проектным
   `TraceConfig`), добавляется `BatchSpanProcessor` (или `SimpleSpanProcessor`
   при `batch=False`). OpenInference-инструментаторы LangChain и auto-entry
   points получают тот же `TraceConfig` с учётом `capture_content`. Глобальный
   OTel-провайдер не назначается владельцем: совместимый мост
   `provider_bridge` делегирует `get_tracer`/flush активному `_HANDLE.provider`.
5. Во время работы `trace_context(...)` кладёт `session.id`, `user.id`,
   `metadata`, `tag.tags` и correlation-поля в OTel-контекст; `run_span_context`
   создаёт спаны `run.claim`/`run.execute` (`openinference.span.kind=CHAIN`) с
   `run.*`-атрибутами, W3C `traceparent`-родителем и `log_context`.
   `current_trace_id()`/`current_traceparent()` читают активный спан через общий
   helper логгера; `prompt_trace_context` получает политику контента через
   `capture_content_enabled()`, не импортируя Phoenix-конфиг.
6. `flush_tracing(timeout_millis=None)` ставит `force_flush` в отдельный поток
   (одно задание за раз) и не блокирует финализацию запуска; ошибка остаётся
   `WARNING` и не меняет статус сценария. `shutdown_tracing()` останавливает
   периодический flush, дожимает и закрывает провайдер, снимает только
   инструментаторы этого слоя, восстанавливает уровни логгеров exporter'а и
   закрывает backend-адаптер (например, локальную сессию Phoenix).

`build_agent` не вызывает `setup_tracing`: фабрика читает активное состояние
`is_tracing_enabled()` и передаёт разрешённый флаг `tracing` в рантайм
саб-агентов (`SubAgentRuntime`). Backend стартует только явный composition root /
entrypoint; entrypoints и UI поднимают слой через
`src.bootstrap.observability.setup_observability()` (см.
[src_infrastructure_observability](./src_infrastructure_observability.md)),
который выбирает backend по нейтральному `ObservabilityConfig`. Прямой вызов
`setup_tracing()` с `config=None` в ядре остаётся совместимым и использует
зарегистрированный legacy-загрузчик.

## Конфигурация

`ObservabilityConfig` (`src/infrastructure/config/observability.py`,
`env_prefix='OBSERVABILITY_'`, TOML-файла нет) содержит общие поля `enabled`,
`backend`, `required`, `batch`, `flush_timeout_ms`, `batch_schedule_delay_ms`,
`periodic_flush_interval_ms`, `capture_content`, `mask_spans`, `probe`,
`probe_timeout`, `auto_instrument`, `instrument_langchain`, уровень логгеров
exporter'а и `service_name`, а также типизированные секции `phoenix`,
`langfuse`, `mlflow`, `opik`. Секции читают только явные поля приложения
(`OBSERVABILITY_<BACKEND>__*`) и не подхватывают vendor-переменные автоматически.
Секреты — только `SecretStr` (env/secrets), в TOML не хранятся; секции
`extra='forbid'` не принимают `capture_content`/`mask_spans`. В production
запрещены `capture_content=true`, `mask_spans=false`, `batch=false` и внешний
HTTP-endpoint.

Совместимый `PhoenixTracingConfig` сохранён в том же модуле: прежние
`PHOENIX_*`, `config/tracing.toml` и профильные оверлеи работают как раньше.
Канонический `PHOENIX_PROJECT` имеет приоритет над алиасом
`PHOENIX_PROJECT_NAME` с предупреждением о конфликте; `PHOENIX_GRPC_PORT`
переопределяет `default_grpc_port`; `autostart`, `probe`, `batch` и остальные
инварианты production действуют по-прежнему. CA-resolver (`ca.py`) отдаёт
приоритет основной переменной (`PHOENIX_CA_CERTIFICATE`), затем
`OTEL_EXPORTER_OTLP_CERTIFICATE`; разные пути — `conflict`, отсутствующий или
нечитаемый файл — `missing`/`unreadable`.

## SPI адаптеров

`src/infrastructure/observability/spi.py` определяет `ObservabilityBackend`
(`id`, `display_name`, `capabilities: BackendCapabilities`, `describe_exporter`,
опциональный `probe`, `prepare_exporter` / `semantic_mapping`,
`feedback_sink`, `close`) и `BaseObservabilityBackend`. `BackendCapabilities`
описывает `spans`, `feedback` с причиной отказа, `trace_lookup`, `metrics`,
`logs`. Реестр `registry.py` лениво импортирует адаптер по идентификатору
(`phoenix`, `langfuse`, `mlflow`, `opik`), поэтому загрузка пакета наблюдаемости
не тянет vendor SDK.

- **Phoenix** (`phoenix_backend.py`): OTLP HTTP/gRPC через общий
  `otlp.build_otlp_exporter`, CA-resolver, `Authorization: Bearer` при
  `api_key`, `project.name` в resource, probe/autostart локального коллектора и
  `PhoenixFeedbackAnnotator` (существующий allowlist-аннотатор по
  `/v1/trace_annotations`, opt-in флаг).
- **Langfuse** (`langfuse_backend.py`): только HTTP OTLP на
  `/api/public/otel/v1/traces`, заголовки `Authorization: Bearer <secret>`,
  `langfuse-project-id`, `x-langfuse-ingestion-version: 4`; feedback —
  HTTP `/api/public/scores` через `LangfuseFeedbackSink` с allowlist-полями
  (`id`, `traceId`, `name`, `value`, `dataType`, `metadata.run_id`), без текста
  и PII.
- **MLflow** (`mlflow_backend.py`): только HTTP OTLP на `/v1/traces`,
  `x-mlflow-experiment-id` и необязательный `x-mlflow-workspace`; feedback
  намеренно выключен (`native_feedback_requires_mlflow_sdk`) без тяжёлого SDK.
- **Opik** (`opik_backend.py`): только HTTP OTLP на
  `/api/v1/private/otel/v1/traces`, `Authorization` без `Bearer`,
  `projectName`/`Comet-Workspace`; feedback выключен
  (`trace_id_mapping_unconfirmed`).

Новые backend'ы изолируют стандартные OTLP env-переменные при создании
exporter'а, чтобы явные поля приложения не смешивались с окружением.

## Периодичность отправки и дожатие буфера

В коллектор уходят **спаны**, не OTel-логи: отдельного `LoggerProvider` нет.

| Механизм | Что делает | Настройка |
|---|---|---|
| `BatchSpanProcessor` | фоновый поток экспортирует батч каждые `batch_schedule_delay_ms` | `batch_schedule_delay_ms`, дефолт **5000** |
| Точечный flush | `force_flush` после терминального статуса запуска | `flush_timeout_ms` |
| Периодический flush | дополнительный `force_flush` по таймеру | `periodic_flush_interval_ms`, дефолт **0** |

Период батча передаётся в `BatchSpanProcessor` напрямую; явная внешняя
`OTEL_BSP_SCHEDULE_DELAY` имеет приоритет и остаётся нетронутой (при
расхождении — `WARNING`). `flush_tracing()` не блокирует вызывающий поток;
`force_flush` не доказывает доставку и ошибка exporter'а остаётся `WARNING`,
не меняя сценарный результат. `shutdown_tracing()` дожимает буфер и закрывает
провайдер.

## Маскирование спанов

`MaskingSpanExporter` создаёт новые `ReadableSpan`/`Event`/`Link`/`Status`/
`Resource` с маскированными атрибутами, не мутируя исходный спан
(`BoundedAttributes._immutable` и `Status._description` не трогаются).
Semantic mapping адаптера выполняется до маскирования; сбой mapping или
маскирования отменяет экспорт fail-closed. Корреляционные ключи (`session_id`,
`thread_id`, `user_id`, `run_id`, `conversation_id`, `worker_id`, `agent`)
задаются одним контрактом `src/infrastructure/logging/correlation.py`: JSON
`metadata` маскируется с сохранением идентификаторов, `user.id`
псевдонимизируется одной идемпотентной функцией. Публичный вход обёртки —
`attach_masking_exporter(provider)`; при выключенном трейсинге и в
не-production профилях `mask_spans`/`capture_content` управляются политикой.

## Приватность

- `capture_content=False` превращается в
  `TraceConfig(hide_inputs=True, hide_outputs=True, hide_input_messages=True,
  hide_output_messages=True)` для всех инструментаторов, включая auto-режим и
  ручные спаны; `prompt_trace_context` передаёт `<REDACTED>` вместо сырого
  шаблона/переменных, сохраняя `prompt.name`/`prompt.version`.
- Базовый `config/tracing.toml` безопасен для любого не-prod профиля:
  `capture_content=false`, `mask_spans=true`. Только
  `config/tracing.local.toml` включает `capture_content=true` и
  `mask_spans=false` для локальной отладки; invariant production запрещает
  небезопасные значения.
- В production в спаны не попадают открытые PII/секреты; `MaskingSpanExporter`
  маскирует атрибуты, события, статус и resource. `verbose=False`: конфигурация
  exporter'а не печатается без маскирования.

## Endpoint'ы, TLS и локальный autostart

- `base_url` Phoenix — HTTP/REST-база без пути OTLP (health-check, ссылка UI и
  `POST {base_url}/v1/trace_annotations`); `traces_url` — фактический OTLP
  endpoint (`<base_url><traces_path>` для HTTP или `grpc_url` с
  `PHOENIX_GRPC_PORT` для gRPC).
- В production внешний коллектор обязан использовать HTTPS; локальный стенд
  может работать через TLS-прокси с проверкой CA.
- Локальный autostart `arize-phoenix` (`phoenix_collector.py`) — только для
  локальных хостов и не входит в зависимости приложения; без пакета
  `arize-phoenix` при `required=True` поднимается `TracingNotInstalledError`, при
  `required=False` слой деградирует. Сессия закрывается `shutdown_tracing()`.
- Битый/отсутствующий CA при `required=False` даёт недоступность probe и
  выключенный трейсинг, не роняя процесс.

## Корреляция запуска и feedback

`current_trace_id()` возвращает 32-hex trace id активного спана (общий helper
логгера), `current_traceparent()` — W3C-заголовок. `AcceptTurnUseCase`
сохраняет `trace_parent`/`trace_id` в `app.runs`; worker передаёт
`trace_parent` в `run_span_context`, поэтому `run.execute` — дочерний спан
accept-спана с тем же `trace_id`. `COALESCE` при resumed/finalize не затирает
ранее сохранённый идентификатор.

Оценки ответов: composition root выбирает annotator по capabilities backend'а
(`build_feedback_annotation_binding` в
`src/infrastructure/observability/feedback.py`). Phoenix с opt-in
`feedback_annotations_enabled`/`PHOENIX_FEEDBACK_ANNOTATIONS_ENABLED` отправляет
HUMAN-аннотацию по allowlist (`trace_id`, `name`, `annotator_kind`, `result`,
`metadata.run_id`, `identifier`) на `POST {base_url}/v1/trace_annotations`;
Langfuse при секрете и `feedback_enabled` — allowlist-оценку в Scores API.
Текст, промпт, пользовательские документы, email, `user_id` и `explanation`
не отправляются. Сбой
(404/5xx/таймаут/сеть) остаётся `WARNING` и не меняет сохранённую оценку.
MLflow/Opik feedback в этом срезе выключены с явной причиной в capabilities.
Детали адаптеров — [src_infrastructure_observability](./src_infrastructure_observability.md).

## Тесты

- `tests/unit/infrastructure/test_observability.py`, `test_span_masking_exporter.py`,
  `test_tracing_local_content.py`, `test_tracing_flush.py`,
  `test_tracing_privacy_contract.py`, `test_tracing_endpoints_and_ca.py`,
  `test_tracing_project_alias.py`, `test_tracing_resource.py`,
  `test_phoenix_annotations.py`, `test_trace_metadata_masking.py`,
  `test_logging.py`, `test_observability_trace_attributes.py`.
- Новые контракты: `test_observability_config.py`,
  `test_observability_backends.py`, `tests/contract/test_observability_vendor_boundary.py`,
  `tests/unit/agent_core/test_build_agent_tracing.py`.
- Спаны и контекст: `tests/unit/agent_core/test_run_span_context.py`,
  `test_observability_spans.py`, `test_prompt_trace_live_span.py`,
  `tests/unit/application/test_observability_accept_span.py`,
  `test_trace_parent_flow.py`, `tests/contract/test_observability_public_api.py`,
  `tests/contract/test_feedback_annotations_contract.py`.
