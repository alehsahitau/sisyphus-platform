# Адаптер исполнения хода (`src/infrastructure/agent_runtime/`)

> Слой: `infrastructure`. Реализует `RunExecutorPort`; знает `agent_core` и
> контракты `application`, но не зависит от `bootstrap`. `application` остаётся
> чистым, `agent_core` не зависит от application-DTO.

## Роль

Пакет разделён по ответственности, чтобы исполнитель не держал в одном файле и
проекцию потока, и разбор чанков, и таблицы исходов:

```text
executor.py        # RegistryRunExecutor: stream/resume, HITL, бюджеты, терминальный статус
executor_support.py # вспомогательные сборки контекста/ошибок исполнителя
projection.py      # _ProjectionAccumulator, _DelegationStreamSink, _pump_graph_stream
citation_payloads.py # проверка кандидатов citations для message.final
terminal_sequence.py # сборка message.final/run.terminal с честным degraded и usage
stream_helpers.py  # разбор чанка/interrupt, перенос ошибок, OTel-атрибуты, отказ batch
executor_stream.py # нормализация потока: дельты, reasoning, скрытие суммаризации
executor_workspace.py # workspace родителя/задачи, task scope и exclusive-writer guard
context_snapshot.py # контекст корневой модели, `/compact` и summary-usage scope
turn_boundary.py   # серверная граница хода (`sisyphus:turn:<run_id>`)
budget.py          # тариф модели и сведение исхода инструмента/ревьюера
usage.py           # UsageLedger: run-scoped бакеты provider/model, дедупликация, price hook
status.py          # RuntimeStatusAdapter
memory_flush.py    # MemoryInboxFlushAdapter: pre-compaction заметка в inbox памяти
skill_curator.py   # адаптер куратора скиллов: изоляция входа и вызов ephemeral-агента
```

Зависимости односторонние: `executor → {projection, citation_payloads, terminal_sequence}`,
`projection → {stream_helpers, budget, usage}`, `terminal_sequence → stream_helpers`;
`stream_helpers`, `budget` и `usage` не зависят от остальных модулей пакета.

`RegistryRunExecutor` реализует `RunExecutorPort`:

```text
RunRequest(agent_id, prompt, user_id, conversation_id, thread_id)
   │
   ├── compose_runtime_user_prompt(prompt)      # граница user_request
   ├── registry.get_handle(agent_id)            # handle_resolver подменяем в тестах
   ├── handle.astream(..., stream_mode=('messages', 'updates', 'values'))
   │       ├── messages → message.delta
   │       ├── updates  → {'__interrupt__': ...} означает паузу HITL
   │       └── values   → todos.updated (дедуп), последний текст → message.final
   ├── бюджеты + goal-predicate + usage/cost
   └── run.terminal{completed | degraded | awaiting_decision | interrupted | failed}
```

## Гарантии (`RunExecutorPort`)

1. **Не бросает наружу**: сбой получения агента или стрима →
   `run.terminal{status: failed, error: {...}}` с типизированным кодом
   ([ошибки](./src_application.md)). Исключение — остановка процесса
   (`SystemExit`/`KeyboardInterrupt` из стрима): run не финализируется, ошибка
   пробрасывается вызывающему, а запуск остаётся `running` до reconcile по
   истечении lease.
2. **Отказ провайдера модели — не «внутренняя ошибка».** HTTP-ответ клиента
   провайдера (`status_code` 401/403/404/429/5xx) и транспортный сбой переводятся
   в `ProviderUnavailableError` с причиной: ключ, права, адрес с `/v1` и модель,
   лимит частоты, повтор позже. Текст исключения (адрес, тело ответа, ключ)
   остаётся в логе. Остальные исключения — `InternalApplicationError`.
3. **Срыв предохранителя шагов — честный терминальный статус.**
   `GraphRecursionError` ловится отдельной веткой до общего `except`:
   есть накопленный/финальный текст → `degraded(step_budget)` с partial-ответом
   и оговоркой (история сохраняется); текста нет →
   `failed(recursion_limit_exceeded)`. В payload и ERROR-лог идут
   `recursion_limit`, `model_call_count`, `tool_call_count`, `last_tool`,
   `agent_id`, `subagent` (legacy-поле), `duration_ms`; аргументы — только digest первых
   16 hex, без PII.
4. **Прерывание — статус, а не ошибка.** LangGraph 1.x подавляет `GraphInterrupt`
   на верхнем уровне и публикует `{'__interrupt__': ...}` в чанке `updates`;
   исполнитель отдаёт `awaiting_decision`. Узкие `except GraphInterrupt` /
   `except GraphDrained` остаются страховкой для вложенных графов и graceful
   shutdown (`interrupted`), но широкий `except Exception` к ним не относится.
   `GraphDrained` означает «граф закончился без `run.terminal`» — нарушение
   контракта исполнителя, поэтому терминал несёт
   `error={code: graph_drained, message}`, и причина доходит до
   `app.runs.error_code`, а не остаётся только в логе.
5. **`thread_id` передаётся всегда**: с привязанным checkpointer LangGraph без
   `configurable.thread_id` падает.
6. **Не хранит состояние**: ни UI, ни историю; проекции только читает.
7. **Состав прерывания не утекает в UI**: в событие попадает только
   `interrupt_count`; связывание с proposal — в `ProposalService`.

## Вливание очереди (`RunSteeringPort`)

`RegistryRunExecutor` реализует и `RunSteeringPort`: `inject_messages` пишет
`HumanMessage` с `id=message_id` в checkpoint через `aupdate_state`. Worker
проверяет способность через `isinstance` по `runtime_checkable`-протоколу:
исполнитель без неё доводит запуск до терминала без немедленной доставки, а
очередь снимает финал. Строковая проба атрибута запрещена — переименование
метода осталось бы незамеченным для статического type-checker'а (`ty`).

## Режимы стриминга

По умолчанию `('messages', 'updates', 'values')`. `'values'` обязателен: без
него нет ни `todos`, ни финального текста, поэтому конфигурация без него
отвергается в `__init__`. `stream_modes=('values',)` используется
детерминированными тестами на fake-модели (`GenericFakeChatModel` не рассчитана
на дополнительные вызовы, которые провоцирует режим `messages`).

`messages` в legacy v1 отдаёт **любое** сообщение графа, включая `ToolMessage`.
Поэтому текст берётся только из AI-сообщений (`_chunk_text`, признак —
`isinstance(..., AIMessage)`; `AIMessageChunk.type` равен `'AIMessageChunk'`,
а не `'ai'`), и `message.delta` содержит исключительно модельный текст. Вывод
инструмента живёт в `tool.result`/`tool.detail`, а `final_text` при деградации
не может стать этим выводом. Разбор `ToolMessage` для карточек идёт отдельной
веткой (`_collect_tool_events`) и от этого фильтра не зависит.

## Наблюдаемость и бюджеты

- Терминальное событие несёт `answer_caveat`, если проверка осталась
  невыполненной; историей он сохраняется вместе с ответом.
- `_ProjectionAccumulator` (`projection.py`) эмитит `tool.start` по `tool_calls` модели и
  `tool.result`/`tool.error` по `ToolMessage`, сопоставляя их по `call_id`.
  Внутренние инструменты рантайма (`write_todos`, `think`) не выдаются
  за действия: у плана есть собственное событие. Синхронного делегирования
  `task`/`task_<name>` больше нет; async-воркеры запускаются инструментами
  `*_async_task` и видны как обычные `tool.*`.
- Citations ответа (`message.final.citations`) собираются run-scoped ledger'ом
  `_ProjectionAccumulator`: только структурированные успешные результаты
  allowlist-инструментов (платформенный источник — `search_memory`), не
  текст/аргументы модели. `citation_payloads.verified_citations` перепроверяет
  кандидатов owner-scoped `citation_verifier` (владелец, ревизия, актуальность),
  дедуплицирует и ограничивает 8; без порта/отказа/изменения citations не
  публикуются. Единая граница текущего запуска (`_current_run_start_index`)
  отсекает историю прошлых ходов в `values`-снимках: executor помечает
  стартовый `HumanMessage` хода серверным id `sisyphus:turn:<run_id>`, который
  переживает checkpoint-resume/steer/HITL; fallback — собранный prompt,
  исходный `turn_prompt` из `app.run_inputs` и legacy-эвристика «финальный AI +
  Human». Resume после failed/degraded/cancel без финального AI, повтор
  одинакового prompt и очередь не захватывают старые tool-результаты; текущие
  (включая несколько вызовов и HITL-resume) не теряются и не дублируются.
  `ToolMessage` без зарегистрированного в `_started_tools` вызова или с чужим
  `name` — подделка: tool-события/citations не эмитятся, `_prime`
  восстанавливает только зарегистрированные вызовы, лог содержит причину без
  payload/ref/PII. Non-JSON/скаляр/список результата, лишние ключи ACI-envelope
  и инструмент вне allowlist citations не дают. Citations — статус источника, а
  не полнота ответа: `degraded` с непустым финальным текстом их получает,
  пустой/пробельный или ошибочный ответ и HITL-пауза — нет. Контракт —
  [src_application_citations](./src_application_citations.md).
- `run_id` передаётся в `trace_context(metadata=...)` и лог-контекст: попадает в
  спаны Phoenix и структурные логи.
- `usage_metadata` (`input_tokens`/`output_tokens`/`total_tokens`) суммируется
  без двойного счёта и попадает в терминальное событие (`usage`) и в
  `app.run_metrics`; строка лога `использование токенов запуска` — `DEBUG`:
  это метрика, а не ключевое бизнес-событие. Run-scoped `UsageLedger`
  (`usage.py`) связывает проекцию родителя и pre-action ревьюера через
  ContextVar (`bind_usage_ledger`/`reset_usage_ledger` из
  `agent_core.agents.usage_ledger`, сброс в `finally`); дедупликация идёт по
  стабильному `message.id` или хэшу usage, поэтому `messages`/`values` и
  финальное состояние считаются один раз. Usage ревьюера входит в общий
  `usage` (включая `total_tokens`), а его provider/model уточняется по
  `response_metadata` best-effort (fallback-модель при наличии метаданных).
  Бакеты `(provider, model)` и `price_hook` подготовлены для будущего расчёта
  стоимости; текущий `cost_usd` считается только по root-токенам родителя,
  стоимость ревьюера с иным provider/model остаётся WIP и не подменяется
  тарифом родителя. Async-воркеры — отдельные durable-запуски: их usage
  остаётся в метриках дочернего запуска и агрегируется по `root_run_id`.
- Durability checkpoint: `handle.astream` получает режим из
  `AgentHandle.checkpoint_durability`; `resume()` — прямой
  `handle.graph.astream`, поэтому передаёт `durability=checkpoint_durability_of(handle)`
  и кладёт `checkpoint_durability` в metadata конфига и span. Нормальный конец
  потока дожидается `AsyncBackgroundExecutor`-барьера фоновых записей до
  терминального события; чанк HITL-interrupt откладывается до закрытия потока,
  и только затем отдаётся `awaiting_decision`. Ошибка записи checkpoint из
  барьера переводит запуск в `failed`, а не `completed`/`awaiting_decision`.
  При жёсткой остановке по бюджету закрытие потока остаётся частью
  `degraded`-пути и не выдаёт `completed`.
- Бюджеты `max_total_tokens`/`max_wall_clock_sec`/`max_cost_usd` проверяются на
  каждом чанке и при добавлении usage pre-action ревьюера; превышение
  **останавливает стрим**, сохраняет уже полученный текст и даёт
  `degraded(token_budget|time_budget|cost_budget)`. Стоимость считается по тарифу
  `config/llm.toml`; без тарифа `max_cost_usd` не применяется. Пост-стримовая
  проверка остаётся
  страховкой, если бюджеты не сработали в цикле. Resume после остановки пока не
  реализован: run терминальный.
- `BudgetFinalizeMiddleware` до жёсткого лимита снимает инструменты и просит
  synthesis-итог: run получает `degraded(budget_finalize)`, а не техническое
  сообщение лимитера. Первая причина деградации побеждает (`stuck_loop` не
  перетирается бюджетом); первый заблокированный вызов `LoopGuardMiddleware`
  восстанавливаем и деградацию не ставит, второй в том же scope даёт
  `stuck_loop`.
- Перед каждым ходом `memory_context_provider` собирает `FileMemoryContext` из
  ядра `MEMORY.md` активной ревизии (`memory_revision`, `memory_epoch`,
  `degradation_status`, `truncated`); непустой `ok`-контекст вставляется блоком
  `<memory_context trust_level="untrusted_data">` до `user_request`. На
  HITL-resume контекст пересобирается: пустой/`read_paused`/`disabled`/`unavailable`
  отзывает старый блок системным сообщением. Сбой памяти не отменяет ход.
- Перед стримом executor сбрасывает `degraded` и состояние `LoopGuardMiddleware`
  (`reset_loop_guard`): сигналы привязаны к asyncio-задаче запуска и не должны
  протекать между run'ами.
- При `[pricing.<provider:model>]` в `config/llm.toml` в `usage` добавляется
  `cost_usd`. Без тарифа поле отсутствует, запуск не падает.
- Терминальный payload содержит `provider`/`model` и `metrics`
  (`first_token_ms`, `tool_calls`, `tool_failures`); worker добавляет
  `queue_wait_ms` и пишет `RunMetrics` в `app.run_metrics` той же транзакцией,
  что и статус. Атрибуты `run.cost_usd`, `run.total_tokens`, `run.degraded_reason`,
  `run.provider`, `run.model`, `run.first_token_ms`, `run.tool_calls`,
  `run.tool_failures` best-effort добавляются в текущий OTel-спан (Phoenix);
  сбой наблюдаемости не роняет run.
- `RunWorker` оборачивает claim и исполнение в переданный composition root
  `trace_context`: спан и `log_context` несут `run_id`, `conversation_id`,
  `worker_id`, `attempt`. Без адаптера исполнение продолжается, спаны не
  создаются.
- `required_tools` (из `TOOL_CRITICALITY` composition root) превращают сбой
  обязательного инструмента в `degraded(required_tool_unavailable)`, даже если
  модель дала ответ. Сбой optional-инструмента статус не меняет.
- Каждый tool-call логируется как `tool` + `args_digest` (sha256, 16 символов)
  и `args_keys`; аргументы и payload в лог не попадают.
- **Goal-predicate:** `_ProjectionAccumulator` (`projection.py`) запоминает последний envelope
  `propose_*`; `unknown_outcome`/`version_conflict`/`forbidden` дают
  `degraded` (`unconfirmed_write`/`tool_error`), успешный повтор снимает ошибку.

## Контекст, `/compact` и workspace фоновой задачи

- **Снимок контекста (`context_snapshot.py`).** `UsageLedger` отдаёт последнюю
  достоверную оценку окна корневой модели (`input_tokens`, `context_window`,
  `cache_read_tokens`, `provider`, `model`), отдельно от накопленного расхода
  запуска. Исполнитель публикует её в `run.terminal.context` (включая
  `awaiting_decision`) и снимает заголовок `/compact [focus]` только на обычном
  новом ходе, передавая директиву `configurable['manual_compaction']`; фокус не
  пишется в логи/события, а исход сжатия (`compacted`, `skipped_*`, `failed`)
  переносится в `compaction` без пользовательского текста. Вызовы суммаризации
  идут под `summary_usage_scope`: их токены входят в `usage`/стоимость, но не
  перезаписывают `latest_context`.
- **Граница хода (`turn_boundary.py`).** Серверный id стартового сообщения
  `sisyphus:turn:<run_id>` переживает checkpoint-resume/steer/HITL и не даёт
  citations и tool-событиям прошлых ходов смешаться с текущим.
- **Workspace саб-агента (`executor_workspace.py`).** Исполнитель находит
  `SubagentTask` по `run_id`/скрытому разговору/владельцу, привязывает workspace
  родителя, `TaskScope`, `WorkspaceWriteGuard` и удерживает эксклюзивную запись
  на время дочернего запуска. Без задачи/владельца или при недоступном sandbox
  запуск отклоняется fail-closed (`sandbox_unavailable`), второй эксклюзивный
  писатель получает `workspace_busy`.

## Worker-режим

Тот же executor использует durable worker (`python -m src.bootstrap.entrypoints.worker`):
исполнение и `resume()` те же, меняется владелец — worker пишет события в
журнал, UI читает через `GetRunSnapshotQuery`. Политика —
[runs](./src_application_runs.md).

## Pre-compaction memoryFlush

`MemoryInboxFlushAdapter` (`memory_flush.py`) реализует узкий порт
`MemoryFlushPort` из `agent_core`: `flush(MemoryFlushRequest)` вызывает
`MemoryInboxService.add_note(user_id, note, source_run_id=run_id)`. Владелец
берётся из `request.user_id` (middleware читает его из проверенного
`configurable.user_id`), текст проходит сканер C1/санитайзер и лимит pending
inbox. Выключенная политика/`inbox=None` — тихий no-op (`False`); отказ сканера,
лимит или сбой хранилища — `WARNING` с событиями `memory_flush_rejected`/
`memory_flush_failed` и `error_type` без текста заметки; исключение наружу не
выходит и run не отменяет. Composition root создаёт адаптер только при
включённой файловой памяти и передаёт его в `MiddlewareDependencies.memory_flush`
через `build_agent_stack`, поэтому per-user графы `UserAgentProvider._build`
получают тот же порт. Детали контракта —
[src_agent_core_agents](./src_agent_core_agents.md#cache-aware-compaction-anchorindex-и-tail_mode)
и [src_application_memory](./src_application_memory.md).

## Диагностика рантайма

`RuntimeStatusAdapter` (`status.py`) собирает `RuntimeStatus` из лямбд
composition root на каждый вызов, без кэширования: позднее связывание
хранилища сразу видно UI. Снимок содержит режим и бэкенды
(`execution_mode`, `persistence_backend`, `proposals_backend`),
флаги памяти и MCP, а также `fallback_reason` — причину деградации исполнения
(`None` в поддерживаемом режиме). Источники передаёт composition root: адаптер
не создаёт и не заменяет зависимости.

## Границы

- `provider`/`model` и непрозрачные `secret_refs` из записи запуска доходят до
  сборки пользовательского графа: `RunRequest` их несёт, worker читает refs из
  `app.run_inputs`, executor привязывает снимок через `run_secret_scope`
  (`RunSecretAccess` в `ContextVar`), а `UserAgentProvider.resolve` разрешает
  ключ из Secret Vault на границе сборки модели с egress-guard. Сырых ключей в
  `RunRequest`/`resume_payload` нет. `reasoning` и поля CognitiveGearshift
  (`requested_model`, `requested_reasoning`, `gearshift_gear`) едут из записи
  запуска в `RunRequest`/`ResumeRequest`, а executor кладёт
  `reasoning` и `gearshift_requested_model`/`gearshift_requested_reasoning`/
  `gearshift_gear` в `RunnableConfig.configurable` на `stream` и `resume`.
  `AgentHandle` кладёт `reasoning` в configurable; middleware передач и
  `ReasoningEffortMiddleware` читают его на ходе модели, а `ReasoningEffortMiddleware`
  применяет выбранный уровень с capability-проверкой.
- События исполнителя проходят через `redacted_event`: строки payload
  редактируются от известных значений секретов текущего запуска
  (`SecretRedactor`/`redaction scopes`, маркер `[REDACTED_SECRET]`), а
  `ToolErrorMiddleware` получает redactor из bootstrap и скрывает секрет в
  тексте ошибки и логе.
- `tool.*` эмитятся по нормализованному потоку LangGraph:
  `_ProjectionAccumulator` берёт `tool_calls` из `messages` и `ToolMessage` из
  `updates`/`values`. Синхронное делегирование и его producer удалены: новые
  `delegation.*` не эмитятся, старые события остаются только для чтения
  журналов UI/диагностики. Async-делегирование работает инструментами
  `*_async_task`, а не `task`/`task_*`.
  `tool.detail` собирается после результата: маскированные превью, лимиты и
  исключение HITL-инструментов по `AgentHandle.interrupt_on`; best-effort для
  живого стрима. Каталог, поля и статусы —
  [reference/events](../reference/events.md).
- `registry` держит `AgentHandle` в кэше процесса; `bind_persistence` сбрасывает
  кэш, поэтому executor всегда видит актуальный checkpointer.

## Тесты

`tests/unit/test_run_executor.py` — дельты/финал, interrupt, usage/cost,
бюджеты, goal-predicate, изоляция `user_request`, отсутствие tool output в
`message.delta`/`final_text`.
`tests/unit/infrastructure/test_usage_ledger.py` — бакеты provider/model, price
hook, дедупликация usage и немедленная `token_budget`.
`tests/unit/agent_core/test_usage_ledger_bridge.py` — ContextVar-мост ledger и
учёт usage ревьюера; `tests/unit/agent_core/test_pre_action_review.py` —
сумма usage ревьюера в терминальном `usage` и скрытие его токенов.
`tests/unit/agent_core/test_checkpoint_durability.py` — конфиг и проброс
durability во все точки графа, барьер закрытия потока и ошибка записи
checkpoint.
`tests/unit/test_citation_ledger.py` — producer citations в `message.final`
(allowlist, forged ToolMessage/чужие/устаревшие refs, граница хода по маркеру/
`turn_prompt`, resume после хода без финального AI, очередь/steer, degraded,
дедуп/лимит, HITL-resume) и запись `metadata.citations` текущей попытки worker'ом.
