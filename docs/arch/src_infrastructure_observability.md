# src/infrastructure/observability — backend-адаптеры и нейтральная наблюдаемость

Пакет содержит vendor-специфичные адаптеры наблюдаемости поверх нейтрального ядра
трейсинга (`src/agent_core/agent_tracing`). Ядро владеет жизненным циклом
`TracerProvider`, маскированием, контекстом и flush/shutdown; адаптер описывает,
куда и с какими заголовками экспортировать спаны, поддерживает ли backend
feedback-аннотации и как проверить коллектор. Composition root выбирает backend по
нейтральному `ObservabilityConfig`, а не по неявному Phoenix-флагу.

```text
src/infrastructure/observability/
├── spi.py               # ObservabilityBackend, BackendCapabilities, BaseObservabilityBackend
├── registry.py          # ленивый реестр backend'ов: phoenix | langfuse | mlflow | opik
├── otlp.py              # общий OTLP HTTP/protobuf и gRPC exporter из ExporterDescriptor
├── config_resolution.py # neutral config + совместимый перевод legacy PHOENIX_*
├── feedback.py          # generic builder feedback-аннотатора по capabilities backend'а
├── phoenix_backend.py   # Phoenix: OTLP, CA/auth, probe/autostart, feedback
├── phoenix_collector.py # локальный in-process Phoenix только для dev-стенда
├── phoenix_annotations.py # HUMAN-аннотации Phoenix и RepositoryRunTraceLookup
├── langfuse_backend.py  # Langfuse: OTLP HTTP и динамическая feedback-capability
├── langfuse_feedback.py # Scores API allowlist без текста и PII
├── mlflow_backend.py    # MLflow: OTLP HTTP, experiment/workspace headers
└── opik_backend.py      # Opik: OTLP HTTP, project/workspace headers
```

Загрузка пакета не импортирует vendor SDK: конкретный адаптер подтягивается
лениво через `registry.get_backend(backend_id, config=...)`. `available_backends()`
возвращает стабильный список `phoenix`, `langfuse`, `mlflow`, `opik`.

## Конфигурация

`ObservabilityConfig` (`src/infrastructure/config/observability.py`, префикс
`OBSERVABILITY_`, `config_files = ()`) — единственный источник выбора backend'а:

- общие поля: `enabled`, `backend`, `required`, `batch`, `batch_schedule_delay_ms`,
  `flush_timeout_ms`, `periodic_flush_interval_ms`, `capture_content`, `mask_spans`,
  `auto_instrument`, `instrument_langchain`, `quiet_exporter_logs`,
  `exporter_loggers`, `exporter_log_level`, `probe`, `probe_timeout`,
  `readiness_attempts`, `service_name`;
- типизированные секции `phoenix`, `langfuse`, `mlflow`, `opik` читают только
  явные `OBSERVABILITY_<BACKEND>__*`; vendor-переменные (`LANGFUSE_HOST`,
  `MLFLOW_TRACKING_URI`, `OPIK_API_KEY` и т.п.) автоматически не подхватываются;
- секреты (`api_key`, `secret_key`) — только `SecretStr`/env, в TOML не хранятся;
  секции запрещают `capture_content`/`mask_spans` (общая приватность не
  переопределяется backend'ом);
- `check_invariants()` проверяет непустой `service_name`, известный уровень
  логгеров, валидный HTTP(S) endpoint, локальность `autostart`, а в `production`
  запрещает `capture_content=true`, `mask_spans=false`, `batch=false`,
  `phoenix.autostart` и внешний `http://` endpoint.

Файла `config/observability.toml` нет намеренно: все значения — дефолты класса и
окружение стенда; файл из одних дефолтов заморозил бы их. Старые `config/tracing.toml`
и профильные `tracing.local.toml`/`tracing.prod.toml` обслуживают совместимый
`PhoenixTracingConfig`.

### Совместимость с legacy Phoenix

`config_resolution.py` явно разделяет два режима:

1. Если в источниках (процесс или dotenv-файлы класса) есть хотя бы один ключ
   `OBSERVABILITY_*`, используется `ObservabilityConfig.load()` как есть. Ошибка
   в ней (неизвестный backend, небезопасный production-endpoint) поднимается и
   **не** откатывается к Phoenix.
2. Если нейтральных ключей нет, старые `PHOENIX_*`, `config/tracing.toml` и
   профильные оверлеи загружаются `PhoenixTracingConfig` и переводятся в
   Phoenix-секцию `ObservabilityConfig` (`observability_config_from_legacy_phoenix`).
   Это сохраняет поведение существующих стендов без миграции env.

Явная нейтральная конфигурация всегда сильнее legacy; для preflight и dev-скриптов
тот же выбор работает по снимку env (`resolve_observability_config_from_mapping`).

## Жизненный цикл

`src/bootstrap/observability.py` — явная граница запуска:

- `setup_observability(config=None, *, force=False)` загружает/принимает
  `ObservabilityConfig` (или совместимый `PhoenixTracingConfig`), вызывает
  `check_invariants()`, получает `(TracingPolicy, backend)` через
  `to_tracing_setup()` и передаёт их в `agent_tracing.setup_tracing(...)`.
- `shutdown_observability()` останавливает активный handle и закрывает backend
  (включая локальную сессию Phoenix).
- Совместимые имена `setup_tracing`/`shutdown_tracing` экспортируются из
  `src.bootstrap` и идут через тот же neutral selector.

Entrypoints (`worker`, `task_worker`, `memory_worker`) и UI (`src/ui_reflex/app.py`)
вызывают bootstrap lifecycle; `build_agent` слой не запускает. При
`OBSERVABILITY_ENABLED=false` возвращается выключенный handle без probe; при
`required=false` недоступный коллектор или отсутствующий пакет дают выключенный
handle и `ERROR`/`WARNING`; при `required=true` — типизированную ошибку ядра
(`CollectorUnavailableError`, `TracingNotInstalledError`, `TracingError`) и `FATAL`.
Ошибка конфигурации старт не маскирует и Phoenix молча не включает.

## Backend-адаптеры

| Backend | OTLP endpoint | Заголовки/CA | Feedback capability |
|---|---|---|---|
| Phoenix | `base_url + traces_path` (HTTP) или `grpc_url` (gRPC), CA-resolver, probe/autostart | `Authorization: Bearer <api_key>`, `project.name`, общий CA resolver | `true`; `PhoenixFeedbackAnnotator` только при `feedback_annotations_enabled` |
| Langfuse | `<base_url>/api/public/otel/v1/traces` (HTTP) | `Authorization: Bearer <secret>`, `langfuse-project-id`, `x-langfuse-ingestion-version: 4` | `true` только при `feedback_enabled=true` и заданном `secret_key`; `LangfuseFeedbackSink` |
| MLflow | `<base_url>/v1/traces` (HTTP) | `x-mlflow-experiment-id`, `x-mlflow-workspace`, `Authorization: Bearer <api_key>` при заданном ключе | `false` (`native_feedback_requires_mlflow_sdk`) |
| Opik | `<base_url>/api/v1/private/otel/v1/traces` (HTTP) | `Authorization` без `Bearer`, `projectName`, `Comet-Workspace` | `false` (`trace_id_mapping_unconfirmed`) |

Новые backend'ы изолируют стандартные `OTEL_EXPORTER_OTLP_*` переменные при
создании exporter'а, чтобы явные настройки приложения не смешивались с окружением.
Общий OTLP-путь (`otlp.py`) поддерживает HTTP/protobuf и gRPC, CA и тестовую
сессию; ошибка подготовки exporter'а подчиняется `required`.

Capabilities объявляются в `spi.BackendCapabilities` (`spans`, `feedback` с
причиной, `trace_lookup`, `metrics`, `logs`). Для Langfuse capability вычисляется
по конфигу: без секрета или при `feedback_enabled=false` она `false` с причиной
(`missing_secret`/`feedback_disabled`), поэтому аннотатор не включается ложно.

## Feedback-аннотации

`feedback.build_feedback_annotation_binding(config, runs=...)` — основной путь
composition root:

- при `enabled=false` или `capabilities.feedback=false` возвращает `(None, None)`;
- иначе вызывает `backend.feedback_sink()`: Phoenix даёт существующий
  `PhoenixFeedbackAnnotator`, Langfuse — `LangfuseFeedbackSink`, MLflow/Opik —
  `None` (без ложного включения);
- при активном sink возвращает пару `(annotator, RepositoryRunTraceLookup(runs))`.

Оба sink соответствуют `FeedbackAnnotationPort` (`annotate(trace_id, run_id,
rating)`) и отправляют только allowlist-поля: Phoenix — `trace_id`, имя,
`annotator_kind=HUMAN`, `result{label, score}`, `metadata.run_id`, `identifier`;
Langfuse — `id`, `traceId`, `name=user_feedback`, `value`, `dataType=NUMERIC`,
`metadata.run_id`. Текст сообщения, промпт, пользовательские документы, email,
`user_id` и explanation не отправляются. Ошибка публикации (404/5xx/таймаут/сеть)
остаётся `WARNING` с `reason`/`error_type` и не меняет сохранённую оценку; запрос
single-shot без ретраев. Application-слой (`RateAssistantMessageUseCase`) пишет
нейтральное «внешняя аннотация оценки не отправлена» и не знает конкретного
vendor.

Старый `phoenix_annotations.build_feedback_annotation_adapters` остаётся
совместимым Phoenix-хелпером для прежних тестов; composition root его не
использует.

## Приватность и деградация

- Ядро трейсинга всегда оборачивает exporter в masking pipeline (при
  `mask_spans=true`; semantic mapping адаптера выполняется до маскирования) и
  fail-closed отменяет экспорт при сбое mapping/маскирования.
- В `production` запрещены `capture_content=true`, `mask_spans=false`,
  `batch=false`, `phoenix.autostart` и внешний `http://`; секреты не попадают в
  `safe_dump()`/логи/спаны, payload аннотаций собирается по allowlist.
- Необязательный коллектор не роняет сценарий: слой деградирует выключенным
  handle, ошибка exporter'а остаётся `WARNING`; `required=true` превращает
  недоступность в типизированный отказ старта.
- UI работает fail-open (`required=false`), worker'ы в production требуют
  коллектор; preflight проверяет выбранный backend (Phoenix — ключ/CA/required,
  Langfuse — project/secret, MLflow — experiment и ключ внешнего endpoint, Opik —
  ключ/project/workspace; HTTPS вне localhost и CA при заданном проверяются для
  всех; неизвестный backend блокируется). `scripts/dev/dev_stack.py` поднимает,
  ждёт и печатает локальный Phoenix только при `backend=phoenix` и `enabled=true`.
- Vendor boundary: `src/agent_core/**` и `src/application/**` не импортируют
  адаптеры/Vendor SDK; composition root работает только со SPI и
  `FeedbackAnnotationPort`. Контракт — `test_observability_vendor_boundary.py`.

## Тесты

`tests/unit/infrastructure/test_observability_config.py`,
`test_observability_backends.py`, `test_observability_feedback.py`,
`test_phoenix_annotations.py`, `test_observability.py`,
`tests/unit/bootstrap/test_observability_lifecycle.py`,
`tests/unit/bootstrap/test_feedback_annotations_wiring.py`,
`tests/unit/test_production_preflight.py`, `tests/unit/test_dev_stack.py`,
`tests/unit/test_worker_entrypoint.py`, `test_task_worker_entrypoint.py`,
`test_memory_curation_worker_entrypoints.py`,
`tests/unit/ui_reflex/test_app_lifespan.py`,
`tests/contract/test_observability_vendor_boundary.py`,
`tests/contract/test_observability_public_api.py`,
`tests/contract/test_feedback_annotations_contract.py`,
`tests/contract/test_env_files.py`, `tests/contract/test_config_files.py`.
