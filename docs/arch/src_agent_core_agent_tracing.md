# src/agent_core/agent_tracing — трейсинг на Arize Phoenix

Наблюдаемость на OpenTelemetry: `phoenix.otel.register()` создаёт tracer provider
с OTLP-экспортёром, `openinference-instrumentation-langchain` оборачивает
callback-manager. Отдельный `CallbackHandler` в агент не прокидывается —
инструментируется библиотека, поэтому спаны получают все графы `create_agent`,
узлы LangGraph и вызовы инструментов.

```text
agent_tracing/
├── settings.py    # PhoenixTracingConfig (env_prefix='PHOENIX_', config/tracing.toml)
├── collector.py   # /healthz (или TCP для gRPC), autostart, закрытие сессии
├── tracing.py     # setup_tracing / shutdown_tracing / TracingHandle
├── masking.py     # MaskingSpanExporter, attributes/events/status/resource, fail-closed
├── context.py     # trace_context(), run_span_context(), current_trace_id(), current_traceparent()
└── errors.py      # CollectorUnavailableError / TracingNotInstalledError
```

## Жизненный цикл

1. `setup_tracing()` идемпотентно на процесс: `enabled` → проверка коллектора
   (HTTP `/healthz` или TCP фактического gRPC endpoint; при необходимости
   `autostart`) → `register(set_global_tracer_provider=False, auto_instrument=False,
   config=TraceConfig)` → явная инструментация LangChain и/или entry points
   `openinference_instrumentor` с проектом `TraceConfig` → приглушение логов
   OTLP-экспортёра с сохранением прежних уровней.
   - Владелец tracer provider — только `_HANDLE`; глобальный OTel-провайдер не
     становится вторым владельцем и не устаревает после пересборки. Для
     совместимых потребителей (`devtools/bench`, `screening`), берущих tracer
     через `opentelemetry.trace.get_tracer`, один раз ставится делегирующий мост
     к `_HANDLE.provider` (или no-op при выключенном трейсинге).
   - `auto_instrument=True` не передаётся в `phoenix.otel.register`: его
     auto-режим вызывает `instrument(tracer_provider=...)` без `config`. Слой
     сам инструментирует entry points с `config=_trace_config(config)` и
     соблюдает `instrument_langchain=False`, не подключая LangChain через
     auto-цикл.
   - TLS CA и период батча подставляются в scoped env только на время
     конструирования экспортёра и восстанавливаются после `register()`.
2. Во время работы атрибуты навешиваются через `trace_context(...)`
   (`session.id`, `user.id`, `metadata`, `tag.tags`). `run_id` входит в
   корреляционные ключи и не маскируется. Worker оборачивает claim и исполнение
   в `run_span_context(...)`: контекст входит до старта спана, поэтому спаны
   `run.claim` и `run.execute` (`execute` включает финализацию) создаются
   OpenInference-трассировщиком активного провайдера с `openinference.span.kind=CHAIN`,
   контекстными атрибутами, `run.*`-атрибутами и проектным `TraceConfig`; при
   выключенном трейсинге остаётся только `log_context`. UI поднимает трейсинг
   в lifespan `src/ui_reflex/app.py` после `bootstrap_app_container()` и закрывает
   в `finally` (`shutdown_tracing()`); при `PHOENIX_REQUIRED=false` недоступный
   коллектор даёт выключенный handle и не роняет UI. `AcceptTurnUseCase`
   обёрнут в `run_span_context` (`phase='accept'`, wiring
   `bootstrap/factories/runs.py`), захватывает W3C `traceparent` и `trace_id`
   активного спана в `app.runs.trace_parent`/`trace_id`; worker передаёт
   `trace_parent` в `run_span_context` и создаёт спаны `run.execute` дочерними
   accept-спану с тем же `trace_id`. UI auth-маршруты привязывают `log_context`
   для login/register/logout/transcribe. Спанов UI decide/cancel и отдельного
   `run.finalize` пока нет.
3. `shutdown_tracing()` — остановка таймера периодического flush,
   `force_flush()` + `shutdown()` провайдера, снятие только инструментаторов
   этого слоя, восстановление прежних уровней логгеров экспортёра, очистка
   моста и закрытие локальной сессии. При `batch=True` обязателен, иначе
   теряется последний батч. `setup_tracing(force=True)` сначала выполняет тот
   же teardown старого handle, поэтому повторная настройка не оставляет
   обёрток на старый провайдер.

## Периодичность отправки и дожатие буфера

В Phoenix уходят **спаны**, а не OTel-логи: отдельного `LoggerProvider` в
проекте нет, и flush спанов к логам отношения не имеет.

| Механизм | Что делает | Настройка |
|---|---|---|
| `BatchSpanProcessor` | фоновый поток экспортирует батч каждые `batch_schedule_delay_ms` | `batch_schedule_delay_ms`, дефолт **5000** |
| Точечный flush | `force_flush` после терминального статуса запуска | `flush_timeout_ms` |
| Периодический flush | дополнительный `force_flush` по таймеру | `periodic_flush_interval_ms`, дефолт **0** (выключен) |

- `phoenix.otel.register()` создаёт `BatchSpanProcessor` внутри и не принимает
  `schedule_delay_millis`; pinned `phoenix.otel.BatchSpanProcessor` этот параметр
  **принимает** (`schedule_delay_millis=...`). Поскольку слой использует
  `register()`, период передаётся стандартной переменной
  `OTEL_BSP_SCHEDULE_DELAY` в scoped-окне вокруг `register()`: SDK читает её в
  конструкторе процессора, после чего прежнее значение окружения
  восстанавливается (включая отсутствие переменной). Явная внешняя настройка
  сохраняет приоритет; два последовательных setup с разными `delay` не
  наследуют значение друг друга.
- `15000` — допустимое, но **более редкое** значение, чем дефолт: спаны
  появляются в Phoenix позже, а потолок дренажа очереди падает примерно втрое
  (2048 спанов / период). Менять осознанно.
- `force_flush` в установленной версии SDK игнорирует `timeout_millis` и
  возвращает `True` даже при провале экспорта; фактическую границу задаёт
  HTTP-экспортёр (`OTEL_EXPORTER_OTLP_TIMEOUT`, 10 с, до 6 ретраев). Поэтому
  успешный `force_flush` не доказывает доставку, и слой не логирует его как
  успех.
- На мёртвом коллекторе один flush занимает ~9–10 секунд. `flush_tracing()`
  поэтому только ставит задание в отдельный поток (одно за раз) и не
  блокирует финализацию запуска; ошибка остаётся `WARNING` и не меняет статус.
- `shutdown_tracing()` дожимает буфер дважды (явный `force_flush` и финальный
  `EXPORT_ALL` внутри `provider.shutdown()`); это идемпотентно и является
  штатным путём закрытия хвоста.
- При недоступном коллекторе спаны копятся в очереди (2048) и затем
  отбрасываются; трейсинг fail-open, сценарий не падает при
  `PHOENIX_REQUIRED=false`.

## Маскирование спанов

`MaskingSpanExporter` оборачивает реальный OTLP-экспортёр и на `export()`
создаёт новые `ReadableSpan`/`Event`/`Link`/`Status`/`Resource` с маскированными
атрибутами (включая resource attributes спанов). В этом пути исходный спан не
мутируется: `BoundedAttributes._immutable` и `Status._description` не
трогаются. Публичный вход один — `attach_masking_exporter(provider)`;
`MaskingSpanProcessor`, `attach_masking_processor` и `mask_span_in_place`
удалены. Если процессор/экспортёр провайдера не удалось обернуть или
маскирование спана упало, экспорт отменяется fail-closed: `setup_tracing`
выключает трейсинг при `required=False` или падает при `required=True`, а не
оставляет экспорт без маски. Корреляционные ключи (`session_id`, `thread_id`,
`user_id`, `run_id`, `conversation_id`, `worker_id`, `agent`) и маскирование JSON
`metadata` задаются одним контрактом `src/infrastructure/logging/correlation.py`:
его используют `MaskingFilter`, `trace_context` и `MaskingSpanExporter`, поэтому
`run_id` и остальные идентификаторы сохраняются, а секреты/PII в значениях
маскируются; `user.id` псевдонимизируется одной идемпотентной функцией.

## Три флага деградации

| Флаг | Смысл |
|---|---|
| `probe` | Проверять `/healthz` (или TCP-порт для gRPC) до регистрации |
| `autostart` | Поднять локальный in-process Phoenix, если коллектора нет (только `local_hosts`) |
| `required` | Падать с `CollectorUnavailableError` вместо тихой деградации (prod) |

Имена полей совпадают с официальными переменными Phoenix
(`PHOENIX_COLLECTOR_ENDPOINT`, `PHOENIX_PROJECT_NAME`, `PHOENIX_API_KEY`).
`PHOENIX_PROJECT` — каноническая переменная проекта (как в pinned
`phoenix.otel.settings`); `PHOENIX_PROJECT_NAME` остаётся алиасом, при
расхождении используется `PHOENIX_PROJECT` с `WARNING`. `PHOENIX_GRPC_PORT`
маппится в `grpc_port` и переопределяет `default_grpc_port` для `protocol=grpc`.

## Почему probe обязателен

OTLP-экспортёр не умеет мягко жить без коллектора: `SimpleSpanProcessor`
экспортирует синхронно при закрытии спана (сетевой таймаут в горячем пути), а
`BatchSpanProcessor` засоряет логи ошибками по таймеру. Отсюда `probe=True`,
`batch=True` по умолчанию (в prod `batch=False` запрещён) и
`quiet_exporter_logs` для случая, когда коллектор отвалился после старта.

## Контекст и async

`trace_context()` — обёртка над `using_attributes`; атрибуты живут в
OpenTelemetry-контексте (`contextvars`). Вход и выход должны происходить **в
одной задаче**: async-генераторы не имеют собственного контекста (PEP 550
отклонён), поэтому `AgentHandle.astream` нужно итерировать в той же задаче, а
не через `create_task`, иначе привязка спанов рвётся.

- `session_id → session.id`, `user_id → user.id`, `metadata → metadata`,
  `tags → tag.tags`.
- `run_span_context` берёт трассировщик из `_HANDLE.provider` и оборачивает его
  в `OITracer` с проектным `TraceConfig`; контекст `trace_context` входит до
  старта спана. `run_span_context` не смотрит в глобальный OTel-провайдер, а
  `current_trace_id()` читает общий с логгером helper (`otel_trace_ids`:
  активный OTel-спан, fallback OpenInference/LangChain) и от провайдера не
  зависит.
- `trace_parent` (W3C `traceparent`) в `trace_context`/`run_span_context`
  разбирается `TraceContextTextMapPropagator` и привязывает remote-родителя до
  старта спана; битый заголовок оставляет спан корневым.
  `current_traceparent()` возвращает W3C-заголовок активного спана.
- `suppressed_tracing()` удалён: публичного API подавления спанов нет.
- Импорт из `openinference.instrumentation`, а не `phoenix.otel`, чтобы слой не
  зависел от Phoenix-SDK (без пакета функции превращаются в no-op).

## Endpoint'ы и протокол

- `base_url` — HTTP/REST-база Phoenix без пути OTLP (`http://host:6006`):
  health-check, ссылка UI и `POST {base_url}/v1/trace_annotations` feedback-адаптера.
- `traces_url` — фактический OTLP endpoint экспортёра и probe:
  для `http/protobuf` это `<base_url><traces_path>`; для `grpc` — `grpc_url` с
  хостом из `base_url` и портом gRPC (`PHOENIX_GRPC_PORT`, иначе
  `default_grpc_port`, дефолт 4317). HTTP-порт `:6006` в gRPC не подставляется;
  TCP-probe проверяет тот же `traces_url`.
- `PhoenixFeedbackAnnotator` всегда использует HTTP `base_url`, даже если
  спаны экспортируются по gRPC.

## Приватность

- `capture_content=False` разворачивается в
  `TraceConfig(hide_inputs=True, hide_outputs=True, hide_input_messages=True,
  hide_output_messages=True)` и применяется ко всем инструментаторам, включая
  auto-режим, и к ручным `run_span_context`. `prompt_trace_context` при этом
  передаёт маркер `'<REDACTED>'` вместо сырого текста шаблона, сохраняя
  `prompt.name`/`prompt.version`.
- Базовый `config/tracing.toml` безопасен для любого не-prod профиля, включая
  `APP_ENV=test`: `capture_content=false`, `mask_spans=true`. Только
  `config/tracing.local.toml` включает `capture_content=true` и
  `mask_spans=false`: в локальной разработке OTLP-спаны Phoenix намеренно
  содержат промпты, ответы и PII (email, телефон, ключи) для отладки;
  regression-тест — `tests/unit/infrastructure/test_tracing_local_content.py`.
- В production в спаны запрещено передавать открытые PII или секреты — только
  технические идентификаторы (`session_id`, хэшированный `user.id`, `agent`,
  `provider`, `model`, `system_prompt_chars`, `run_id`); `MaskingSpanExporter`
  маскирует атрибуты, события и статус.
- `verbose=False`: стандартный вывод Phoenix печатает конфигурацию без
  маскирования; логирование идёт через `MaskingFilter`.

## Корреляция запуска и аннотации оценок

`current_trace_id()` (`context.py`) возвращает 32-hex trace id активного спана
через общий с `ProfileFilter` helper (`src/infrastructure/logging/trace_ids.py`:
активный OTel-спан, fallback OpenInference/LangChain) или `None`, если трейсинг
выключен либо спана нет. `current_traceparent()` отдаёт W3C-заголовок активного
спана; `AcceptTurnUseCase` сохраняет его в nullable `app.runs.trace_parent`
вместе с `trace_id`. Worker передаёт `record.trace_parent` в
`run_span_context`, поэтому `run.execute` — дочерний спан accept-спана с тем же
`trace_id`. При финализации `current_trace_id()` пишется в `app.runs.trace_id`
через `COALESCE(%s, trace_id)`: resume без нового спана не затирает ранее
сохранённый идентификатор; `trace_parent` так же сохраняется через `COALESCE`.
Оба поля внутренние и в публичный API-allowlist не входят.

Опция `PHOENIX_FEEDBACK_ANNOTATIONS_ENABLED` (дефолт `false`, активируется
вместе с `PHOENIX_ENABLED=true`) включает best-effort отправку оценки
лайк/дизлайк/снятие как HUMAN-аннотации в Phoenix:

- оценка `1` → `label=like, score=1`, `-1` → `dislike/-1`, `0` → `cleared/0`;
- `RateAssistantMessageUseCase` после успешной записи/удаления оценки читает
  `trace_id` запуска и синхронно с коротким таймаутом адаптера (`1.5` с)
  вызывает `POST {base_url}/v1/trace_annotations` — без фоновой задачи, чтобы
  не оставлять сирот; цена — ограниченная задержка ответа UI при включённой
  опции;
- payload строится по allowlist: `trace_id`, `name="user_feedback"`,
  `annotator_kind="HUMAN"`, `result`, `metadata={"run_id": ...}`,
  `identifier="sisyphus-feedback:<run_id>"`; текст сообщения, промпт, email,
  `user_id` и `explanation` не отправляются и не маскируются (их нет по
  построению); TLS CA и bearer-ключ берутся из `PhoenixTracingConfig`;
- 404 (трейс мог ещё не дойти до коллектора), 5xx, таймаут и сетевой сбой
  остаются `WARNING` без payload и не меняют сохранённую оценку; повторов и
  outbox в MVP нет;
- внешние аннотации хранятся в Phoenix и не удаляются удалением аккаунта или
  разговора в приложении — это отдельное окно retention оператора Phoenix.

## TLS, CA и auth

Prod-профиль запрещает внешний коллектор по `http://`. Для локального
prod-like стенда используется NGINX-прокси `phoenix-tls`, который терминирует
TLS и проксирует OTLP в `phoenix:6006` (топология — [deployment](./deployment.md)).

- Единый resolver CA (`agent_tracing/ca.py::resolve_ca_certificate`) читает
  `PHOENIX_CA_CERTIFICATE` (приоритет; также `ca_certificate` конфига) и
  `OTEL_EXPORTER_OTLP_CERTIFICATE`. Если заданы оба разных пути — ошибка
  `conflict`; отсутствующий/нечитаемый файл — ошибка `missing`/`unreadable`.
  Его используют health-check, `_register_provider` (scoped env на время
  `register()`, после — восстановление прежнего окружения), feedback-annotator
  и `scripts/ops/production_preflight.py`.
- Сертификат должен содержать SAN с именем upstream (`phoenix-tls`) — иначе
  hostname-проверка не пройдёт.
- Auth: `PHOENIX_ENABLE_AUTH=true`, `PHOENIX_SECRET`, `PHOENIX_ADMIN_SECRET`.
  Admin secret можно использовать как bearer для OTLP только на стенде;
  в production нужен system API key, а admin secret убирается.
- Битый или отсутствующий CA не роняет процесс при `required=false`: health-check
  возвращает недоступность, трейсинг выключается.
- Если коллектор недоступен на старте, повторной попытки нет: процесс живёт с
  выключенным трейсингом до рестарта. `/readyz` проверяет БД, а не Phoenix.

## Локальный `autostart`

`arize-phoenix` не входит в зависимости приложения: пакет тянет серверный
стек, поэтому ставится только для локальной отладки —
`uv pip install arize-phoenix==23.2.0`, версия совпадает с образом (Phoenix
v23.2.0 с закреплённым digest). Runtime-экспорт спанов работает
на `arize-phoenix-otel` и от этого пакета не зависит.

`px.launch_app(port=...)` устарел: порт задаётся окружением `PHOENIX_PORT`.
Сессия живёт в памяти процесса; для постоянного инстанса — `make phoenix-up`.
Без `px.close_app()` поток сервера печатает `PythonFinalizationError` при
shutdown — `shutdown_tracing()` закрывает сессию. `px.Client` не используется:
спаны читаются официальным клиентом `phoenix.client.Client(base_url=...)`.

## Открытые вопросы

- `prompt_trace_context` подключён к live-пути (`AgentHandle.prompt_template`):
  `prompt.name`/`prompt.version` пишутся в активный спан, а `trace_context`
  добавляет `prompt_name`/`prompt_version` в `log_context`; ручной LLM-eval
  промптов остаётся решением владельца ([plan](../plans/plan.md)).

## Тесты

`tests/unit/infrastructure/test_observability.py`,
`test_span_masking_exporter.py`,
`test_tracing_local_content.py` (локальный профиль сохраняет prompt/output/PII в OTLP-спанах),
`test_tracing_flush.py` (scoped период батча, shutdown/force-пересборка, восстановление логгеров, неблокирующий flush),
`test_tracing_privacy_contract.py` (auto-инструментаторы с TraceConfig и `instrument_langchain=False`),
`test_tracing_endpoints_and_ca.py` (HTTP/gRPC endpoint, `PHOENIX_GRPC_PORT`, единый CA-resolver и preflight),
`test_tracing_project_alias.py` (`PHOENIX_PROJECT`/алиас, изоляция env-валидации),
`test_phoenix_annotations.py` (payload/trace lookup/fail-open, REST base),
`test_middleware_logging.py`, `test_logging.py`, `test_trace_metadata_masking.py` (единый контракт корреляции/metadata/trace id),
`tests/unit/agent_core/test_run_span_context.py` (`current_trace_id`, parent traceparent),
`tests/unit/agent_core/test_observability_spans.py` (OpenInference-контекст/kind/маскирование run-спанов),
`tests/unit/agent_core/test_prompt_trace_live_span.py` (prompt.name/version и скрытие шаблона),
`tests/unit/application/test_observability_accept_span.py` (accept-спан и захват trace_parent),
`tests/unit/application/test_trace_parent_flow.py` (сквозной trace accept→execute),
`tests/unit/infrastructure/test_run_trace_parent_migration.py` (миграция trace_parent),
`tests/contract/test_observability_public_api.py` (удалённые legacy API),
`tests/unit/infrastructure/test_observability_trace_attributes.py` (атрибуты спана и HITL-логи);
`tests/unit/domain/` и contract-тесты проверяют отсутствие Phoenix/agent_core
в приложении.
