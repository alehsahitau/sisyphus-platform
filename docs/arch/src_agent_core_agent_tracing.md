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
├── masking.py     # MaskingSpanExporter, attributes/events/status, fail-closed
├── context.py     # trace_context(), run_span_context(), current_trace_id(), suppressed_tracing()
└── errors.py      # CollectorUnavailableError / TracingNotInstalledError
```

## Жизненный цикл

1. `setup_tracing()` идемпотентно на процесс: `enabled` → проверка коллектора
   по `health_path` (при необходимости `autostart`) → `register()` →
   инструментация LangChain → приглушение логов OTLP-экспортёра.
2. Во время работы атрибуты навешиваются через `trace_context(...)`
   (`session.id`, `user.id`, `metadata`, `tag.tags`). `run_id` входит в
   корреляционные ключи и не маскируется. Worker оборачивает claim и исполнение
   в `run_span_context(...)`: создаются спаны `run.claim` и `run.execute`
   (`execute` включает финализацию), а `run_id`, `conversation_id`,
   `worker_id`, `attempt` попадают и в спан, и в `log_context`; вложенные спаны
   агента наследуют контекст. `AcceptTurnUseCase` обёрнут в `trace_context`
   (`phase='accept'`, wiring `bootstrap/factories/runs.py`); UI auth-маршруты
   привязывают `log_context` для login/register/logout/transcribe. Спанов UI
   decide/cancel и отдельного `run.finalize` пока нет.
3. `shutdown_tracing()` — остановка таймера периодического flush,
   `force_flush()` + `shutdown()` + снятие инструментации + закрытие локальной
   сессии. При `batch=True` обязателен, иначе теряется последний батч.

## Периодичность отправки и дожатие буфера

В Phoenix уходят **спаны**, а не OTel-логи: отдельного `LoggerProvider` в
проекте нет, и flush спанов к логам отношения не имеет.

| Механизм | Что делает | Настройка |
|---|---|---|
| `BatchSpanProcessor` | фоновый поток экспортирует батч каждые `batch_schedule_delay_ms` | `batch_schedule_delay_ms`, дефолт **5000** |
| Точечный flush | `force_flush` после терминального статуса запуска | `flush_timeout_ms` |
| Периодический flush | дополнительный `force_flush` по таймеру | `periodic_flush_interval_ms`, дефолт **0** (выключен) |

- `phoenix.otel.register()` создаёт `BatchSpanProcessor` внутри и не принимает
  `schedule_delay_millis`; `phoenix.otel.BatchSpanProcessor` этот параметр тоже
  не принимает (расхождение с его docstring). Период передаётся стандартной
  переменной `OTEL_BSP_SCHEDULE_DELAY`, которую SDK читает в конструкторе
  процессора; `_register_provider` выставляет её через `setdefault` до
  `register()`, поэтому явная внешняя настройка сохраняет приоритет.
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
создаёт новые `ReadableSpan`/`Event`/`Link`/`Status` с маскированными
атрибутами. В этом пути исходный спан не мутируется: `BoundedAttributes._immutable`
и `Status._description` не трогаются. `attach_masking_processor` оставлен как
совместимый вход и оборачивает экспортёры `SimpleSpanProcessor`/
`BatchSpanProcessor`; `MaskingSpanProcessor` — no-op deprecated. Legacy-функция
`mask_span_in_place` оставлена для обратной совместимости и всё ещё мутирует
эти поля; runtime её не использует.
При ошибке маскирования спаны не отправляются (fail-closed), а не уходят
частично очищенными.

## Три флага деградации

| Флаг | Смысл |
|---|---|
| `probe` | Проверять `/healthz` (или TCP-порт для gRPC) до регистрации |
| `autostart` | Поднять локальный in-process Phoenix, если коллектора нет (только `local_hosts`) |
| `required` | Падать с `CollectorUnavailableError` вместо тихой деградации (prod) |

Имена полей совпадают с официальными переменными Phoenix
(`PHOENIX_COLLECTOR_ENDPOINT`, `PHOENIX_PROJECT_NAME`, `PHOENIX_API_KEY`).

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
- `suppressed_tracing()` — для служебных LLM-вызовов: прогрев, заголовок
  диалога, health-check.
- Импорт из `openinference.instrumentation`, а не `phoenix.otel`, чтобы слой не
  зависел от Phoenix-SDK (без пакета функции превращаются в no-op).

## Приватность

- `capture_content=False` (production-профиль) разворачивается в
  `TraceConfig(hide_inputs=True, hide_outputs=True, hide_input_messages=True,
  hide_output_messages=True)`. Локальный профиль включает `capture_content=True`
  и `mask_spans=False`: в разработке OTLP-спаны Phoenix намеренно содержат
  промпты, ответы и PII (email, телефон, ключи) для отладки; regression-тест —
  `tests/unit/infrastructure/test_tracing_local_content.py`.
- В production в спаны запрещено передавать открытые PII или секреты — только
  технические идентификаторы (`session_id`, хэшированный `user.id`, `agent`,
  `provider`, `model`, `system_prompt_chars`, `run_id`); `MaskingSpanExporter`
  маскирует атрибуты, события и статус.
- `verbose=False`: стандартный вывод Phoenix печатает конфигурацию без
  маскирования; логирование идёт через `MaskingFilter`.

## Корреляция запуска и аннотации оценок

`current_trace_id()` (`context.py`) возвращает 32-hex trace id активного
OTel-спана или `None`, если трейсинг выключен либо спана нет. Worker читает его
внутри `run_span_context` при финализации и пишет в nullable `app.runs.trace_id`
через `COALESCE(%s, trace_id)`: resume без нового спана не затирает ранее
сохранённый идентификатор. Поле внутреннее и в публичный API-allowlist не входит.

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

- `PHOENIX_CA_CERTIFICATE` — путь к CA для health-check (`/healthz`).
- `OTEL_EXPORTER_OTLP_CERTIFICATE` — тот же CA для OTLP-экспортёра;
  `_register_provider` выставляет его из `ca_certificate`, если переменная не
  задана.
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

- `register()` регистрирует глобальный tracer provider; при появлении второго
  источника трейсов нужно решить, кто владеет provider, либо перейти на
  `set_global_tracer_provider=False`.
- `prompt_trace_context` подключён к live-пути (`AgentHandle.prompt_template`):
  `prompt.name`/`prompt.version` пишутся в активный спан, а `trace_context`
  добавляет `prompt_name`/`prompt_version` в `log_context`; ручной LLM-eval
  промптов остаётся решением владельца ([plan](../plans/plan.md)).

## Тесты

`tests/unit/infrastructure/test_observability.py`,
`test_tracing_local_content.py` (локальный профиль сохраняет prompt/output/PII в OTLP-спанах),
`test_tracing_flush.py` (период батча, неблокирующий flush, таймер),
`test_phoenix_annotations.py` (payload/trace lookup/fail-open),
`test_middleware_logging.py`, `test_logging.py`,
`tests/unit/agent_core/test_run_span_context.py` (`current_trace_id`),
`tests/unit/agent_core/test_prompt_trace_live_span.py` (prompt.name/version в спане и логах),
`tests/unit/application/test_observability_accept_span.py` (accept-спан),
`tests/unit/infrastructure/test_observability_trace_attributes.py` (атрибуты спана и HITL-логи);
`tests/unit/domain/` и contract-тесты проверяют отсутствие Phoenix/agent_core
в приложении.
