# src/agent_core/agents — движок и middleware для `create_deep_agent`

Принцип пакета: **«модули определяют, builder создаёт, composition root связывает,
agent factory принимает»**.

```text
src/agent_core/agents/
├── settings.py       # AgentSpec / SubAgentSpec / AgentCapabilities + AgentRuntimeConfig
├── middlewares/      # фабрики middleware + helpers (degraded, _retry_compat, _labels)
│   ├── steering.py            # ModelSteeringMiddleware: очередь сообщений на каждом вызове модели
│   ├── tool_error.py          # ToolErrorMiddleware: маскирование PII + лог
│   ├── tool_retry.py          # ToolRetryMiddleware: allow-list + классы ошибок
│   ├── attempts.py            # ToolAttemptMiddleware: номер попытки внутри retry
│   ├── model_retry.py         # ModelRetryMiddleware
│   ├── model_fallback.py      # ModelFallbackMiddleware (+ validate_fallback_privacy)
│   ├── prompt_caching.py      # PromptCacheMiddleware: system/tools Anthropic + prompt_cache_key OpenAI
│   ├── anchor_index.py        # AnchorIndexExtractor: детерминированные якоря сжимаемой истории
│   ├── memory_flush.py        # MemoryFlushPort + компактная заметка pre-compaction flush
│   ├── gearshift.py           # GearshiftMiddleware: переключение модели/effort по передачам
│   ├── summarization.py       # ContextEditSummarizationMiddleware (deepagents, backend offload)
│   ├── context_editing.py     # ContextEditingMiddleware (очистка старых ToolMessage/аргументов)
│   ├── context_budget.py      # пороги контекста от окна модели и общий token counter
│   ├── decision_models.py     # обёртки ModelRouter/AutoMode: fail-open/fail-closed
│   ├── critical_rubric.py     # CriticalRubricMiddleware: рубрика после критической мутации
│   ├── tool_screening.py      # ToolScreeningMiddleware: pre-filter вызовов до HITL
│   ├── human_in_the_loop.py   # HumanInTheLoopMiddleware
│   ├── model_call_limit.py    # ModelCallLimitMiddleware
│   ├── budget_finalize.py     # предупреждение + synthesis без tools до лимита
│   ├── loop_guard.py          # блокировка повторяющихся tool+args
│   ├── tool_call_limit.py     # ToolCallLimitMiddleware
│   ├── todo_list.py           # TodoListMiddleware
│   ├── subagents.py           # SubAgentMiddleware (deepagents)
│   ├── tool_policy.py         # AgentToolPolicyMiddleware
│   ├── degraded.py            # ContextVar с причиной деградации
│   └── _retry_compat.py       # минимальные retry-предикаты (без копии цикла)
├── builders.py       # build_middlewares / main / subagent / reviewer
├── delegation_events.py  # ContextVar-мост событий стриминга субагента
├── subagents.py      # task_<name>, CompiledSubAgent и декларативные SubAgent
└── factory.py        # create_deep_agent_graph(), build_agent() -> AgentHandle
```

## Разделение ответственности

1. **Middleware-модули** экспортируют `create_*_middleware(...)`. Готовых
   глобальных экземпляров нет: каждая фабрика создаёт свежий объект.
2. **`builders.py`** собирает упорядоченный стек по `AgentCapabilities` и
   `MiddlewareDependencies`; для субагентов есть отдельные сборщики, чтобы они
   не копировали политики родителя.
3. **Composition root** (`src/bootstrap/factories/assembly.py`) подключает инструменты и
   `MiddlewareDependencies`, а `AgentRegistry` кэширует `AgentHandle`.
4. **`factory.py`** передаёт стек и нативные параметры `subagents=`, `backend=`,
   `skills=`, `memory=`, `permissions=`, `interrupt_on=` в
   `deepagents.create_deep_agent()`.

`AgentCapabilities` наследует runtime-поля и их дефолты от `CapabilityDefaults`
(единственный источник для секции `[capabilities]`); `resolve_with_runtime`
строит проекцию по `CapabilityDefaults.model_fields`, а фабрики middleware и
builder'ы берут числовые дефолты из `CAPABILITY_DEFAULTS`. Parity проверяет
`tests/unit/agent_core/test_capability_defaults_parity.py`.

## Порядок middleware

Хуки `before_*` идут сверху вниз, `after_*` — снизу вверх, `wrap_*` образуют
матрёшку (первый — внешний). Есть два разных порядка, и их нельзя путать:

- **builder-порядок** `build_middlewares` (список, который передаётся в
  `middleware=`): `ModelSteering` (только при подключённой очереди запуска;
  читает очередь один раз на вызов модели — механика доставки в
  [src_application_runs](./src_application_runs.md)), `TodoList`,
  `Summarization` (при `capabilities.summarization=True`), `ContextEditing` (при
  `capabilities.context_editing=True` и известном окне модели), `Think` (при
  явном `capabilities.think`; сохраняет бюджеты `config/harness.toml`), кастомный
  `SubAgent`, `ModelCallLimit` + `BudgetFinalize` + `ToolCallLimit` +
  `LoopGuard`, `ModelFallback` (внешний) + `ModelRetry` (внутренний), `ToolError`
  (внешний) + `ToolRetry` (внутренний) + `ToolAttempt`, `ToolScreening` (при
  `deps.screening`, до HITL), кастомный `HumanInTheLoop` или инспекционный,
  `AgentToolPolicy`, `capabilities.extra_middleware`, затем `CriticalRubric`
  (добавляется фабрикой после builder'а). Для новых middleware этот порядок
  сохраняется только внутри их общего блока;
- **effective-порядок** после сборки `create_deep_agent` 0.7.53 (контракт
  `tests/contract/test_agent_middleware_order.py`): deepagents сам строит core,
  заменяет совпавшие по `.name` слоты на месте, вставляет остальные новые
  middleware сразу после последнего core-слота и только затем добавляет
  profile/skills/tail:
  1. `FilesystemMiddleware`;
  2. `SubAgentMiddleware` (если включены native/general-purpose субагенты);
  3. `_ParentNotifierMiddleware`;
  4. `SummarizationMiddleware` (наш replacement остаётся в этом core-слоте);
  5. `PatchToolCallsMiddleware`;
  6. новые custom-middleware в builder-порядке (`ModelSteering`, `TodoList`,
     `ContextEditing`, кастомный `SubAgent` без core-слота, `ModelCallLimit`,
     `BudgetFinalize`, `ToolCallLimit`, `LoopGuard`, `ModelFallback`,
     `ModelRetry`, `ToolError`, `ToolRetry`, `ToolAttempt`, `ToolScreening`,
     кастомный `HumanInTheLoop` без base-слота, `AgentToolPolicy`,
     `extra_middleware`, `CriticalRubric`);
  7. profile extra-middleware: `ToolSchemaSanitizerMiddleware`,
     `ReasoningProtocolMiddleware`, `ReasoningContentPassbackMiddleware` (когда
     семейство требует passback), `ThinkMiddleware` (наше replacement остаётся
     здесь даже при builder-позиции выше), `ReasoningEffortMiddleware`;
  8. `SkillsMiddleware` (при непустом `capabilities.skills`; контент —
     [src_agent_core_skills](src_agent_core_skills.md));
  9. prompt-caching slot `AnthropicPromptCachingMiddleware` (встроенный
     deepagents заменён нашим `PromptCacheMiddleware` по `.name`);
  10. `MemoryMiddleware` (при `capabilities.memory`);
  11. `HumanInTheLoopMiddleware` (при `interrupt_on`; replacement на месте);
  12. `UnsupportedContentMiddleware`;
  13. `ModelRefusalMiddleware`;
  14. `_ToolExclusionMiddleware` (последним, если у профиля есть
      `excluded_tools`).

Следствия effective-порядка: `TodoList`/`ContextEditing`/лимиты/ретраи идут
после `PatchToolCalls`, но до profile-санитайзеров; `Think` (replacement) —
после блока ретраев, в profile-слоте; `AgentToolPolicy` — до
`HumanInTheLoop`; `HumanInTheLoop` — в tail deepagents, а не до
`AgentToolPolicy`. Сборщики не воспроизводят core-стек вручную.

### CognitiveGearshift и reasoning-передача

`GearshiftMiddleware` (`middlewares/gearshift.py`) добавляется composition
root'ом в `extra_middleware` при `DECISION_MODELS_GEARSHIFT_ENABLED` и получает
узкую `GearshiftPolicy` (пороги `Score`, интервал классификации, dwell,
`max_shifts`, `breaker_repeats`, effort-уровни), `DecisionModelGuard` и
частичную карту `models_by_gear`. Middleware активна только если в
`RunnableConfig.configurable` пришёл auto-запрос модели/effort и непустой
`gearshift_gear` (`low|standard|high`); иначе она no-op и классификатор не
вызывает. Состояние `gearshift`/`gearshift_effort` — JSON-примитивы
(ступень, счётчики вызовов, флаги breaker, `run_id`, хэши сигнатур в окне 4) без
Pydantic-моделей и без текста сообщений/аргументов инструментов, поэтому
`JsonPlusSerializer` пишет и читает его без предупреждений. `abefore_model`
учитывает вызовы модели, запускает вопрос `Score` `complexity` (в `state`
уходит только обрезанный до 2000 символов пользовательский текст с маркером
обрезки), двигает передачу максимум на одну ступень с dwell/лимитом, а
детерминированный Semantic Circuit Breaker по повтору хэшированных сигнатур
ответов/инструментов открывает breaker, один раз поднимает ступень до `high`
при доступной модели/effort и блокирует классификатор до нового
`HumanMessage`. Любой сбой/не-OK/невалидный `Score` не меняет передачу и
пишет WARNING без payload; `awrap_model_call` подставляет модель ступени
только для auto-модели. Синхронный `before_model` безопасно инициализирует
состояние без классификатора.

`ReasoningEffortMiddleware` (`harness/reasoning.py`) перед run-level
`configurable['reasoning']` читает `request.state['gearshift_effort']`: непустое
значение передачи имеет приоритет (включая `'auto'`, снимающее прежний
run-level override), а пустое/отсутствующее возвращает прежнее поведение.
Проверка capability модели и мягкий пропуск неподдерживаемого уровня
сохраняются для обоих путей; при выборе другой модели передачи проверка
применяется уже к ней, потому что `ReasoningEffortMiddleware` стоит в
profile-слое после custom `GearshiftMiddleware`.

Потоковые `message.delta`/`reasoning.delta` проходят границу
`AgentHandle.astream`: `sanitize_stream_message` вырезает `<think>`-блоки в
`reasoning_content` и маскирует PII в reasoning до того, как чанк увидит
проекция событий; `ReasoningProtocolMiddleware` остаётся постобработкой
собранного ответа модели.

### Критическая рубрика применённых критических мутаций

- `CriticalRubricPolicy` (`AgentCapabilities.critical_rubric`) — неизменяемая
  политика спеки с текстом рубрики, списком триггерных инструментов и
  `max_iterations` (по умолчанию 2). Политика задаётся спекой агента; в
  платформенных спеках (`assistant`, `support_assistant`, `research_assistant`)
  она не включена. Клиент, `RunRequest` и состояние графа текст рубрики не
  задают.
- Глобальный выключатель — `AgentRuntimeConfig.critical_rubric_enabled`
  (дефолт `False`), env-ключ `AGENT_CRITICAL_RUBRIC_ENABLED`; в
  `config/agents.toml` поле не дублируется, пока равно дефолту. Политика на
  спеке делает агента кандидатом, флаг включает middleware.
- `factory.py` добавляет `CriticalRubricMiddleware` после сборки стека
  middleware и резолва `chat_model`; per-user графы проходят через ту же
  фабрику, поэтому получают middleware, а субагенты и агенты без политики —
  нет. `AgentHandle.middleware` показывает
  `CriticalRubricMiddleware`; при выключенном флаге его нет.
- `CriticalRubricMiddleware` наследует
  `deepagents.middleware.rubric.RubricMiddleware` и оценивает ход только в
  `after_agent`/`aafter_agent`, когда в текущем ходе (сообщения после последнего
  настоящего `HumanMessage`, не синтетического `rubric_grader`) есть
  критический вызов из `AIMessage` и его `ToolMessage` с envelope:
  `status=ok`, `error_code=None`, `data.applied is not False`,
  `data.status` не `no_change`/`error`. Отклонённые, ожидающие, ошибочные,
  read-only, прошлые ходы, Q&A и сообщения грейдера не запускают оценку.
- Перед вызовом базового `after_agent` middleware подставляет фиксированную
  рубрику в копию состояния, вызывает `_reset_for_new_rubric` (новый проход
  после терминального исхода) и объединяет служебные поля с результатом.
  `GraphBubbleUp`/HITL-прерывание пробрасывается без оценки до resume.
  Грейдер использует модель агента (та же privacy-граница).
- `max_iterations=2`: первичная оценка, не более одной ревизии и финальная
  оценка. Терминальный `max_iterations_reached` даёт
  `degraded(rubric_max_iterations)`, `grader_error` и `failed` —
  `degraded(rubric_grader_error)`; промежуточный `needs_revision` деградацию не
  ставит. `unverified` отдельной причины не образует: финальный проход с
  исчерпанием лимита остаётся `rubric_max_iterations`, промежуточный продолжает
  ревизию. Исключение грейдера или неподдерживаемый structured output сохраняют
  финальный ответ; критерии, объяснения и транскрипт в логи и события не
  попадают.
- Шаг графа расширяется на `critical_rubric_turns = max_iterations` модели
  (`step_budget(..., critical_rubric_turns=...)`), чтобы цикл ревизии не упирался
  в `GraphRecursionError`; `model_call_limit` при этом не повышается.

### Раскрытие инструментов общего агента

- `assistant` получает доменные инструменты через внутренний in-process
  MCP-шлюз (см. [src_agent_core_mcp](./src_agent_core_mcp.md)); композиция
  помечает их `defer_loading`. `with_deferred_skill_tools` ставит кастомный
  `SkillsMiddleware` с полным bundle как resolver и
  `DeferredToolGateMiddleware`, а `with_mcp_tool_search` — один bind/hybrid
  `ToolSearchMiddleware` (даже при `MCP_TOOL_SEARCH_ENABLED=false` для
  внутренних имён).
- `SkillsMiddleware` раскрывает инструменты по `metadata.include_tools` после
  чтения `SKILL.md` (у `structured-plan` это рабочий набор процедуры); гейт
  отклоняет вызов скрытого инструмента до скилла или `tool_search` и не
  ослабляет HITL: подтверждение остаётся за `HumanInTheLoopMiddleware`.
- При `MCP_TOOL_SEARCH_NATIVE_ENABLED=true` и без fallback-провайдеров общий
  агент получает гибрид `McpToolSearchMiddleware`; для сертифицированной
  прямой OpenAI/Anthropic модели работает provider-native поиск, а
  `native_tool_search` в метаданных запуска разрешает deferred-вызов через
  гейт. Для остальных моделей/провайдеров выбирается bind-ветка с прежним
  гейтом до скилла/поиска.

### Политика durability checkpoint

- `AgentRuntimeConfig.checkpoint_durability` (`AGENT_CHECKPOINT_DURABILITY`,
  дефолт `async`) принимает `async | sync | exit`; значение нормализуется по
  регистру, неизвестное отвергается валидатором при загрузке. `async` сохраняет
  прежнее неблокирующее поведение, `sync` ждёт запись checkpoint до следующего
  superstep, `exit` пишет только на выходе.
- Effective-режим сохраняется в `AgentHandle.checkpoint_durability`, попадает в
  `base_metadata` и лог (сборка, старт/финиш запуска и потока) без PII.
  `AgentHandle.ainvoke/astream`, `subagents._run_subagent/_stream_subagent` и
  нативные `CompiledSubAgent` invoke/ainvoke передают общий
  `checkpoint_durability_of(handle)` в LangGraph; строковые литералы режима вне
  `settings.py` не дублируются.
- `AgentHandle.astream` в `finally` закрывает поток графа (`aclose`), поэтому
  ранний выход потребителя тоже запускает барьер фоновых checkpoint-записей
  LangGraph. Барьер и терминальные статусы исполнителя — в
  [src_infrastructure_agent_runtime](./src_infrastructure_agent_runtime.md).

### Бюджет контекста

- Backend агента выбирается один раз в `build_agent_at_depth`:
  `spec.backend or StateBackend()`. Тот же объект получают
  `build_main_middlewares(..., backend=..., model=...)` и
  `DeepAgentGraphParams.backend`; суммаризатор не создаёт второй `StateBackend`.
  Прямой вызов builder с `summarization=True` без `backend`/`deps.backend`
  отклоняется `ValueError`. `_build_optional_kwargs` передаёт `backend=` в
  `create_deep_agent` из `params.backend`.
- Суммаризатор — `ContextEditSummarizationMiddleware` (наследник
  `deepagents` `SummarizationMiddleware`, `.name == 'SummarizationMiddleware'`),
  выгружающий вытесненную историю в тот же backend. Порог по умолчанию —
  80% окна модели (`summarization_trigger_fraction=0.8`), удержание — 15%
  (`summarization_keep_fraction=0.15`); окно берётся из явного
  `context_window` (capability сервера/каталога) или
  `model.profile['max_input_tokens']`. Укорачивание аргументов использует
  `max_length`/`truncation_text` из `compute_summarization_defaults` и те же
  доли, отключается `summarization_truncate_args=False`. Без известного окна
  остаются сообщения `summarization_trigger`/`summarization_keep`.
- Общий `usage_aware_token_counter` считает токены приближённо с учётом
  `usage_metadata` последней модели; Anthropic получает `chars_per_token=3.3`.
- `create_context_editing_middleware` строит `ContextEditingMiddleware` с
  `ClearToolUsesEdit`: `trigger = max(1, int(max_input_tokens *
  context_editing_trigger_fraction))`, `keep = context_editing_keep`
  (дефолты `CapabilityDefaults`: `0.35` и `3`), `clear_tool_inputs=True`
  (аргументы исходного tool call очищаются вместе с результатом) и
  `exclude_tools = interrupt_on ∪ capabilities.side_effect_tools`.
  Результаты HITL и side-effect инструментов не трогаются. Тот же
  `ClearToolUsesEdit` передаётся в `ContextEditSummarizationMiddleware`: перед
  проверкой 80%-порога суммаризации он пробует очистить старые tool results на
  копии запроса и, если порог опустился ниже, не сжимает историю целиком. Слой
  не добавляется без известного окна модели или при `context_editing=False`.
  Серверный Anthropic `context_management`/`clear_tool_uses_20250919` не
  включается: поле есть в pinned `langchain-anthropic`, но per-request override
  и совместимость с шлюзами/прокси не подтверждены; контракт — клиентский
  `ClearToolUsesEdit`. Контракт проверяют
  `tests/unit/agent_core/test_context_budget.py`,
  `test_summarization_compaction.py`.
- `build_ollama` выставляет `ChatOllama.profile = {'max_input_tokens': num_ctx}`
  до кэширования, поэтому локальная модель тоже получает token-aware окно.
- Субагент не наследует `context_window`, `reasoning_capability` и
  `summarization_model` родителя (`_resolve_subagent_deps` очищает их):
  его окно и capability относятся к его собственной модели. В
  `RunnableConfig.configurable` compiled-субагента `model_reasoning_capability`
  заменяется capability его handle (или удаляется), а не остаётся от родителя.
- Поля объявлены в `AgentCapabilities` и `CapabilityDefaults` и переносятся
  `resolve_with_runtime`; валидация требует
  `summarization_keep_fraction < summarization_trigger_fraction` и `keep >= 1`.
  Значения по умолчанию не дублируются в `config/agents.toml`.

### Cache-aware compaction, AnchorIndex и tail_mode

- **AnchorIndex.** `AnchorIndexExtractor` (`middlewares/anchor_index.py`,
  чистый Python без LLM) до вызова суммаризатора регулярками извлекает из
  сжимаемой части истории: UUID (`run_id`, `conversation_id`, `proposal_id`,
  `trigger_id`, `secret_id` и голые UUID), VFS/S3-пути (`/skills/`, `/memory/`,
  `/memories/`, `/product-memory/`, `/input/`, `/conversation_history/`,
  `users/<id>/...`), URL, коды ошибок/`snake_case` и числовые ограничения
  (даты, единицы, лимиты). Результат дедуплицирован, сортируется по категории
  и значению, ограничен `200` якорями/`300` символами на якорь/`12000`
  символами блока и детерминированно помечает обрезку.
- **Три блока сводки.** `ContextEditSummarizationMiddleware._create_summary`/
  `_acreate_summary` оборачивают LLM-сводку в `[ANCHOR_INDEX]` (дословный
  детерминированный список, не перефразируется моделью), `[SESSION_SUMMARY]`
  (дефолтный промпт требует разделы «Цель», «Решения», «Открытые вопросы»,
  «Мутации» и сохраняет media-reference addendum deepagents) и `[RECOVERY_HINT]`
  (детали остались в истории/сообщениях и сохранённом файле истории; для поиска
  названий диалогов доступен `session_search`, но он не ищет по содержимому
  сообщений). Offload/media-механика и `_summarization_event` deepagents не
  меняются; якоря считаются по полному `messages_to_summarize` до обрезки
  промпта.
- **`tail_mode`.** `AgentCapabilities.tail_mode` (`'legacy' | 'lean'`, дефолт
  `'lean'`), `min_tail_user_messages=2` пробрасываются в суммаризатор. В
  `lean` дословный хвост ограничивается бюджетом
  `clamp(0.025 * max_input_tokens, 4000, 20000)` (без окна — fallback `8000`),
  но не расширяется сверх `keep`; последние `min_tail_user_messages` реальных
  `HumanMessage` (кроме индекса 0, иначе один длинный ход навсегда блокировал бы
  сжатие) сохраняются дословно даже сверх бюджета. Внутри хвоста старые
  `ToolMessage` заменяются однострочным стабом
  `[tool_result collapsed: <tool_name> status=<ok|error>]`; результаты
  последнего `AIMessage.tool_calls` и сообщения с media-ссылками остаются
  целыми. `legacy` сохраняет прежние cutoff/partition без стабов.
- **MemoryFlush.** `memory_flush_enabled` (дефолт `True`) и
  `memory_flush_lead_fraction` (дефолт `0.05`) в `AgentCapabilities` задают
  soft-порог `summarization_trigger_fraction - lead` (или
  `summarization_trigger * (1 - lead)` в сообщениях). На нём
  `ContextEditSummarizationMiddleware` один раз на `(user_id, thread_id, run_id)`
  (LRU `256`) строит детерминированную компактную заметку из сжимаемых
  сообщений и отдаёт её узкому порту `MemoryFlushPort`/`MemoryFlushRequest`
  (`MiddlewareDependencies.memory_flush`); `agent_core` не обращается к
  БД/S3. `user_id`/`run_id`/`thread_id` берутся из `configurable` запуска.
  Ошибка/таймаут порта — `WARNING` с `event=memory_flush_failed` без текста
  заметки, ход продолжается; отсутствие порта/владельца/выключенный флаг —
  no-op. Пустая заметка не расходует однократную попытку run.
- **`prepare_ahead`.** `AgentCapabilities.prepare_ahead_enabled` (дефолт
  `False`) на `0.85 * compaction_trigger` запускает фоновую задачу подготовки
  черновика (отдельного `auxiliary.compression` в репозитории нет — fallback на
  модель суммаризации, включая настроенный `summarization_provider`, без
  agent-prompt reuse). Кэш — LRU `64` по `(user_id, thread_id)` с lock;
  черновик применяется только если не изменился SHA-256 отпечаток всего
  диапазона (длина, `id`/роль/контент/tool-поля каждого сообщения), поэтому
  замена или перестановка средних сообщений инвалидирует черновик. При росте
  истории cutoff сдвигается, поэтому устаревший черновик часто игнорируется —
  это безопасное ограничение, а не ошибка. Фоновая задача запускается в чистом
  `contextvars.Context()` (без наследования `_AGENT_CALL`/config родителя),
  одновременно выполняется не более `4` задач; `cancel_prepare_ahead()` отменяет
  незавершённые, а done-callback снимает pending-слот при отмене/ошибке. Ошибки
  задач пишут `WARNING` (`prepare_ahead_failed`), не роняют run и не
  повторяются для того же диапазона; checkpoint state не меняется.

### Мелкие инварианты

- `AgentSpec.name` ограничен `^[a-z0-9_\-]+$`: имя входит в имя графа, теги спанов
  и `task_<name>`.
- `ToolCallLimitMiddleware` принимает `'continue' | 'error'`, а
  `ModelCallLimitMiddleware` — `'end' | 'error'`; маппинг `'end' -> 'continue'`
  выполняется в `build_middlewares`.
- Переопределённые хуки `ModelCallLimitMiddleware.before_model/abefore_model` и
  `ToolCallLimitMiddleware.after_model/aafter_model` сохраняют
  `@hook_config(can_jump_to=['end'])`: без него LangChain 1.7 не строит
  условное ребро и `jump_to='end'` теряется.
- Необязательные аргументы `create_deep_agent` (`response_format`,
  `context_schema`, `checkpointer`, `store`) передаются только при `is not None`,
  чтобы не затирать внутренние дефолты.
- Рекурсивная ссылка `AgentCapabilities.subagents -> SubAgentSpec -> AgentSpec`
  разрешается `model_rebuild()` в конце `settings.py`; при изменении моделей не
  забывай про этот вызов.
- Описание инструмента делегирования, тег спанов и сообщение пустого ответа —
  дефолты `DelegationSection` (`AgentRuntimeConfig.delegation`; env
  `AGENT_DELEGATION__*` или `[delegation]` в `config/agents.toml`).
- Пользователь для инструментов берётся из `configurable.user_id`, который кладёт
  `AgentHandle`, а не из аргументов, сгенерированных моделью.

## `session.id`: metadata перебивает OTel-контекст

Инструментация LangChain берёт `session.id` из metadata в порядке
`session_id → conversation_id → thread_id`, и это значение перебивает атрибут из
`trace_context`. Поэтому `AgentHandle._prepare` явно кладёт
`run_metadata['session_id'] = resolved_session`; `user_id` инструментатор из
metadata не читает — он приходит только через `trace_context(user_id=...)`.

## Лимиты, бюджеты и деградация

- `recursion_limit` — бюджет superstep'ов одной инвокации, а не запуска. Каждый
  `before_model`/`after_model` узел middleware, каждый `before_agent`/
  `after_agent` и каждый tool call тратят шаг. Поэтому бюджет вычисляется по
  собранному графу (`step_budget`):
  `entry + steps_per_turn * (model_call_limit + 1 + critical_rubric_turns) +
  tool_call_limit + 1`, где `steps_per_turn = 1 + before_model + after_model`; у
  агента с включённой критической рубрикой `critical_rubric_turns` равно
  `max_iterations` политики, у остальных — 0. Действует
  `max(config_floor, required)`; повышение пишется в лог с составом графа.
  `config/agents.toml` задаёт только пол (`recursion_limit`,
  `subagent_recursion_limit`), а не магическую константу; env-дубля в
  `environment/.env.local.sample` нет.
- Жёсткие предохранители: `recursion_limit`, `model_call_limit`,
  `tool_call_limit` (`limit_exit_behavior`). Дефолты бюджетов: у основного
  агента `model_call_limit=100`, `tool_call_limit=200`,
  `loop_guard_threshold=10`; у субагента `[subagent_capabilities]` —
  `model_call_limit=15`, `tool_call_limit=10`.
- Мягкий выход из цикла: `BudgetFinalizeMiddleware` ставится сразу после
  `ModelCallLimitMiddleware`, читает `run_model_call_count` из state и на
  `budget_warn_fraction` (по умолчанию 0.75) подмешивает эфемерное
  предупреждение, а на предпоследнем вызове снимает `tools`/`tool_choice` и
  просит synthesis-итог. Лимитер остаётся жёстким backstop'ом; такой run
  завершается `degraded(budget_finalize)`.
- `LoopGuardMiddleware` накопительно за запуск считает точные вызовы
  `(agent_scope, thread_id, run_id, tool, sha256(args))` и на десятом одинаковом
  вызове возвращает модели envelope `loop_detected` вместо исполнения;
  `agent_scope` не даёт повторам саб-агента расходовать счётчик родителя.
  Разные аргументы — новая работа: вариативный счётчик по имени инструмента не
  ведётся. Первая блокировка восстанавливаема: запуск не деградирует, а
  следующий вызов модели сохраняет инструменты. Второй заблокированный вызов в
  том же `(agent_scope, thread_id, run_id)` (тот же ключ или другой) помечает
  run `degraded(stuck_loop)`, и `BudgetFinalizeMiddleware` на следующем вызове
  модели снимает инструменты. Side-effect инструменты (`propose_*`, `execute`)
  guard не блокирует. Envelope отказа несёт полный ACI-набор
  (`status=error`, `error_code=loop_detected`, `retryable=false`, `impact=high`,
  `hint`, `message`, `warnings=[]`, `truncated=false`,
  `next_cursor=provenance=artifact_ref=null`), а не усечённый словарь.
- Бюджеты `max_total_tokens`/`max_wall_clock_sec`/`max_cost_usd` живут в `AgentCapabilities` и
  `[capabilities]`; executor проверяет их по ходу стрима, останавливает его при
  превышении, сохраняет частичный текст и отдаёт `degraded`
  (`token_budget`/`time_budget`/`cost_budget`).
- `AgentSpec.capabilities.resolve_with_runtime()` накладывает `[capabilities]`
  из `config/agents.toml` на поля, которые спека не задала явно.
- `ModelCallLimitMiddleware`/`ToolCallLimitMiddleware`/`BudgetFinalizeMiddleware`/
  `LoopGuardMiddleware` пишут причину в `ContextVar` (`middlewares/degraded.py`);
  **первая причина побеждает** — `stuck_loop` не перетирается `budget_finalize`.
- `required_tools` в `AgentCapabilities` включает для этих инструментов
  error-handler, который помечает run `degraded(required_tool_unavailable)`.
  Явно заданный набор (`required_tools` присутствует в
  `capabilities.model_fields_set`, включая пустой кортеж общего агента и
  support/research) не перезаписывается: глобальный каталог
  `TOOL_CRITICALITY` из composition root дополняет только спеки без явного
  поля и только инструментами их bundle. Поэтому общий агент не деградирует
  из-за глобального required-каталога.
  Оценивается и envelope-ошибка инструмента (`status=error/unavailable/denied`),
  а не только исключение; берётся последний результат по имени инструмента, так
  что успешный повтор после сбоя закрывает проблему.
  `optional`-инструменты при сбое не меняют терминальный статус. Executor
  превращает причину в `run.terminal{status: degraded, degraded_reason}`, а не
  `completed`. Внутри `ContextVar` лежит **мутабельная ячейка**, а не строка:
  LangSmith оборачивает вызовы модели/инструментов в `asyncio.create_task`, и
  `ContextVar.set()` в дочерней задаче не вернулся бы executor'у. Сброс
  (`reset_degraded`/`reset_loop_guard`) изолирован по run-задаче: параллельные
  запуски не стирают счётчики и причину друг друга.
- `allow_user_mcp` — per-spec политика: `False` запрещает `UserAgentProvider`
  добавлять пользовательские MCP-инструменты к графу. Это не runtime-дефолт и
  не наследуется от `[capabilities]`; так read-only агент поддержки не получает
  чужие инструменты.
- Goal-predicate: write-инструмент с `unknown_outcome`/`version_conflict`/
  `forbidden` тоже даёт `degraded` (`unconfirmed_write`/`tool_error`).
  Последний успешный результат снимает ошибку.

## Ретраи

- `ToolRetryMiddleware` получает allow-list `capabilities.retryable_tools`
  (только идемпотентное чтение).
  `propose_*` и `execute` запрещены валидацией.
- `retry_tool_on` не повторяет терминальные ошибки (`ValueError`, `TypeError`,
  `KeyError`, `PermissionError`, `FileNotFoundError`, `NotImplementedError`):
  они уходят в `ToolErrorMiddleware`. Транзиентные (сеть, таймауты, прочие
  runtime-сбои) ретраятся.
- `middlewares/_retry_compat.py` хранит только минимальные предикаты
  (`default_retry_on`, `should_retry_exception`, `retry_tool_on`), потому что
  импорт приватного `langchain.agents.middleware._retry` запрещён контрактом.
  Циклы, backoff, `GraphBubbleUp` и `on_failure` делегируются базовым
  `ModelRetryMiddleware`/`ToolRetryMiddleware` LangChain 1.7; локальный слой
  добавляет только логирование и маскирование PII.
- `ModelFallbackMiddleware` делегирует базовому LangChain 1.7 цикл перебора,
  `fallback_on` и санитизацию провайдер-специфичных cache-полей
  (`cache_control`, `prompt_cache_key`, session affinity); локальный слой
  пишет `WARNING`/`ERROR` о попытках и сохраняет privacy guard `Local → Cloud`.

## Prompt caching

`PromptCacheMiddleware` (`middlewares/prompt_caching.py`) применяет политику
prompt caching через `wrap_model_call`/`awrap_model_call` на копии запроса
(`request.override(...)`), не мутируя исходный. Имя слота совпадает со
встроенным `AnthropicPromptCachingMiddleware` deepagents: `create_deep_agent`
заменяет его по `.name`, поэтому встроенный слой не добавляет `cache_control`
в `model_settings` и не помечает хвост истории. Корневой агент получает
middleware через `MiddlewareDependencies.extra_middleware`
(`src/bootstrap/factories/prompt_caching.py`), вложенные `SubAgentSpec` —
через `with_prompt_cache_subagents` в `extra_middleware` своих capabilities;
general-purpose субагент наследует слот по имени.

- Семейство модели определяется по `get_model_provider`/`get_model_identifier`
  (`models/identity.py`), `_llm_type` и имени класса без сети.
- `auto`: Anthropic/Claude — `anthropic_ephemeral`; OpenAI/OpenAI-compatible —
  `openai_cache_key`; неподдерживаемые провайдеры — no-op. Явные режимы
  применяются только к своему семейству, `off` выключает слой.
- `anthropic_ephemeral`: `cache_control={'type':'ephemeral','ttl':...}`
  добавляется к последнему текстовому блоку system-сообщения и последнему
  определению инструмента (`BaseTool.extras`; Anthropic-словарь — копией;
  OpenAI-словари и прочие форматы не меняются), если приблизительный размер
  стабильного префикса `system+tools` достигает `prompt_cache_min_tokens`.
  Повторный вызов идемпотентен, существующий `cache_control` не перезаписывается.
- `openai_cache_key`: в `model_settings` добавляется
  `prompt_cache_key = sha256(f'{user_id}:{thread_id}:{prefix_fingerprint}')[:32]`
  (32 hex); `user_id`/`thread_id` берутся из `get_config()['configurable']`,
  без них ключ не ставится. Отпечаток считается только по стабильному
  `system+tools` без пользовательских сообщений; существующий ключ
  (`model_settings`, `model_kwargs`, `extra_body`) сохраняется.
- `prompt_cache_user_prefix_enabled=False` по умолчанию: сообщения истории,
  `memory_context` и пользовательские документы не получают `cache_control`.
  Opt-in помечает только завершённый `AIMessage`-блок как границу
  пользовательского префикса и никогда не помечает `HumanMessage`.
- Ошибка определения модели или построения запроса — fail-open: `WARNING` с
  `error_type` без payload, обработчик получает исходный запрос. Настройки
  берутся из `ProviderHarnessSection` выбранной модели; санитизация
  `ModelFallbackMiddleware` при смене модели продолжает действовать, а
  middleware применяет стратегию к фактической модели попытки.

## Саб-агенты

`subagents.py` не импортирует `factory` в рантайме: `build_agent_at_depth`
передаётся параметром `build_agent`, что разрывает цикл `factory ↔ subagents`.

- Граф саб-агента компилируется один раз при сборке инструмента `task_<name>`,
  а не на каждый вызов делегирования.
- Guard по глубине строгий (`depth >= max_subagent_depth`); при `0`
  делегирование отключено. Дубли `delegation_tool_name` отвергаются.
- Declarative `build_declarative_subagents`: если у `SubAgentSpec` задан
  `provider` или непустые `model_params`, модель строится
  `get_chat_model(provider or config.default_provider, **model_params)` и важнее
  `default_model` родителя; при `provider is None` и пустых `model_params`
  наследуется `default_model`. Harness-секция `think` для субагента также
  учитывает `model_params['model']`.
- `recursion_limit` саб-агента: явный `SubAgentSpec.recursion_limit`, иначе
  бюджет его собранного графа (`build_agent_at_depth`), иначе
  `AgentRuntimeConfig.subagent_recursion_limit` как пол. Граф субагента
  считает свои шаги отдельно; вызов `task_<name>` стоит родителю один tool call.
- Субагент получает дефолты из `[subagent_capabilities]` (обычно
  `model_call_limit=15`, `tool_call_limit=10`), чтобы честный
  `degraded(subagent_step_budget)` наступал раньше `GraphRecursionError`.
  Исчерпание бюджета субагента помечает родительский run явно:
  `ToolErrorMiddleware` превращает исключение в `ToolMessage`, но причина
  деградации уже записана.
- `SubAgentSpec.inherit_tool_names` — allow-list инструментов родителя при
  `inherit_tools=True`. Пустой кортеж означает «не наследовать ничего»;
  наследовать side-effect/interrupt-инструменты запрещено **любому**
  `SubAgentSpec` (не только `reviewer`): валидатор спеки и runtime-фильтр
  `_inherited_tools` отсекают их по `capabilities.side_effect_tools` +
  `interrupt_on`, даже если спек изменён через `model_copy`/инъекцию.
  Наследование снимает `extras['defer_loading']` с копии инструмента:
  deferred-флаг — представление родителя, а субагент не получает родительский
  `ToolSearchMiddleware`/скилл.
- `SubAgentSpec.mode='fork'` поддержан только при `subagent_mode='native'`:
  `tools`/`both` публикуют изолированный `task_<name>` без истории родителя,
  поэтому сборка с fork в этих режимах падает с `ValueError`, а не подменяет
  режим молча.
- `AgentCapabilities.allow_shell_execute` субагента передаётся в его
  `AgentToolPolicyMiddleware`: `False` скрывает `execute` даже при shell-бэкенде,
  `True` оставляет инструмент; `filesystem_mode` фильтрует ФС-инструменты
  независимо от shell.
- `_resolve_subagent_deps` строит fallback-модели из собственных
  `capabilities.fallback_providers` субагента и выставляет его `provider` как
  `primary_provider`. При смене провайдера чужие fallback-модели родителя не
  наследуются.
- Саб-агент получает checkpointer, store и флаг трейсинга родителя
  (`SubAgentRuntime`). Без общего checkpointer `interrupt_on` в спеке субагента
  не может сохранить точку остановки; общий thread/namespace нужен, чтобы
  `Command(resume=...)` родителя дошёл до `interrupt()` субагента. Оба способа
  публикации (`task_<name>` и `CompiledSubAgent`) поддерживают HITL.
- HITL субагента проходит через тот же durable proposal-слой, что и родителя:
  `interrupt_on` должен ссылаться на инструмент, для которого executor умеет
  построить предложение (`propose_*`, write/destructive MCP). Иначе run
  честно завершается `failed(proposal_unavailable)`, а не применяет действие.
- Саб-агент не наследует историю сообщений (режим `isolated`); родителю
  возвращается только финальный текст. Тег спанов — `AgentRuntimeConfig.delegation.tag`.
- Нативный `CompiledSubAgent` оборачивается в `_wrap_compiled_subagent`:
  `_invoke_async` читает субагента `astream(stream_mode=['messages','values'])`,
  чтобы отдать видимый текст и reasoning фрагментами, а не одним ответом.
  Вывод инструментов субагента в события не попадает. События уходят через
  `delegation_events`: исполнитель выставляет приёмник в `ContextVar`, потому
  что граф собирается один раз в реестре и не получает callback на запуск.
  Без приёмника обёртка работает как раньше — `ainvoke` без стрима.
- Задача `task_<name>` передаётся субагенту как `<delegated_task
  trust_level="untrusted_data">` через `isolate_untrusted_block`: закрывающий
  тег внутри текста экранируется, поэтому пользовательский текст и веб не
  выходят из блока данных и не становятся инструкцией верхнего уровня.
- Перед всплытием `GraphBubbleUp` обёртка обеих форм публикации эмитит
  `delegation.interrupt` с именем субагента и коррелирующим `call_id`
  (из `RunnableConfig.metadata['lc_tool_call_id']` для `task_<name>`). Мост-событие
  не попадает в `app.run_events`: исполнитель запоминает имя и проставляет
  `app.proposals.origin_subagent`, чтобы карточка HITL показала владельца
  вопроса. Вложенная делегация сохраняет самого глубокого субагента.

### Учёт usage субагентов

- Исполнитель привязывает к запуску `UsageLedger`
  (`src/infrastructure/agent_runtime/usage.py`) через `ContextVar`-мост
  `bind_usage_ledger`/`reset_usage_ledger` в `subagents.py`; сброс идёт в
  `finally`, поэтому следующий запуск в том же контексте не видит чужой ledger.
  Родительская проекция и субагенты пишут в один ledger; дедупликация — по
  стабильному `message.id` либо хэшу usage, поэтому поток `messages`, снимок
  `values` и финальное состояние не удваивают токены.
- `_run_subagent` (tools-режим, `ainvoke`), `_stream_subagent` (native-стрим) и
  нативные `CompiledSubAgent` invoke/ainvoke извлекают `usage_metadata` либо
  `response_metadata.token_usage` сообщений субагента и передают их с
  provider/model из `handle.provider`/`handle.model_name`. Если в
  `response_metadata` есть фактическая `model_name`/`model_provider` (включая
  fallback-модель, когда провайдер её сообщает), бакет уточняется best-effort;
  без метаданных остаётся модель handle.
- Токены раскладываются по бакетам `(provider, model)`; root-токены родителя
  учитываются отдельно для его стоимости. `max_total_tokens` проверяется и при
  добавлении usage субагента: превышение сразу помечает запуск
  `degraded(token_budget)`. `price_hook`/`bucket_cost_usd` — заготовка для
  будущего расчёта стоимости субагентов; текущий `cost_usd` запуска считается
  только по root-токенам родителя, чтобы не выдавать неполную сумму по чужому
  тарифу за полную.

## Прикладные инструменты (ACI) и HITL

Спеки декларативны, инструменты подключает composition root
(`src/bootstrap/tools/tool_catalog.py` + `tool_bundles.py`): разметка
критичности живёт в `TOOL_CRITICALITY`, side-effect-множество собирается из
неё; HITL-инструменты объявляются в `interrupt_on` спеки, а inbox-заметка
памяти (`propose_memory_note`) остаётся side-effect без interrupt
(подтверждение заметки — решением пользователя и куратором, не графом).

| Инструмент | Effect | Критичность | Где истина |
|---|---|---|---|
| `search_memory` | read-only | `optional` | активные файлы памяти (`MemoryWorkspaceService`) |
| `propose_memory_note` | write только в inbox | `side-effect` | `MemoryInboxService`, куратор активирует отдельно |
| `propose_support_issue` | write (HITL при publisher) | `side-effect` | черновик обращения + подтверждение |
| `session_search` | read-only | `optional` | `ConversationReadModelPort.search_conversations_by_title` |

`session_search` (`bootstrap/tools/session_search_tool.py`) ищет только названия
неудалённых диалогов владельца (включая `research`) через envelope
`conversation_titles`/`untrusted_data`; содержимое сообщений не читается и
`user_id` берётся из `RunnableConfig.configurable`.

Внутри `ToolRetryMiddleware` стоит `ToolAttemptMiddleware`: он видит каждую
попытку, которую библиотека иначе скрывает, и передаёт номер через
`ContextVar`. Без привязанного приёмника он прозрачен.

Память при `FileMemoryConfig.enabled` — read-only файлы пользователя:
`/memory/` (активная ревизия через `UserMemoryBackend`), `/input/`
(исходные файлы через `InputFilesBackend`), `/product-memory/` (пакованная
продуктовая библиотека, ядро `PRODUCT.md` также инжектируется в system prompt
как `<product_memory trust_level="reference_data">`); пользовательские скиллы
`/skills/user/` монтируются только `assistant` и его саб-агентам.
Инструменты — `search_memory` и `propose_memory_note` (заметка в inbox, не
каноническая память). Наборы задаёт `tool_bundles.py` (`BUNDLES` / совместимый алиас
`FILE_MEMORY_BUNDLES`); при `FILE_MEMORY_ENABLED=false` маршруты `/memory/`,
`/input/` не монтируются, а `search_memory`/`propose_memory_note` остаются в
наборе и возвращают честный `degraded`/`disabled` envelope. Веб-поиск,
поддержка и пользовательские MCP-инструменты подключаются тем же composition
root'ом из `src/bootstrap/tools/{search,support,user_mcp}_tools.py` и
`src/bootstrap/tools/file_memory_tools.py`. Envelope у всех общий; критичность
инструментов чтения — `optional`/`required`, side-effect — `side-effect`
(`propose_memory_note` — `side-effect` без HITL, только inbox).

Контракт ответа — канонический `build_envelope` в
`src/application/shared/envelope.py`: `ENVELOPE_KEYS` = `status`, `data`,
`error_code`, `retryable`, `impact`, `alternatives`, `hint`, `warnings`,
`truncated`, `next_cursor`, `provenance`, `artifact_ref`; `message` добавляется
только у отказа (`ERROR_ENVELOPE_KEYS`). Dict-инструменты
(`bootstrap/tools/tool_envelope.py`, `shared/operations.py::operation_error`)
собирают ответ через этот builder; строковый JSON-протокол MCP в
`agent_core/mcp/tools.py::_encode_envelope` повторяет ту же форму, потому что
матрица слоёв запрещает импорт `application` из `agent_core`, и сверяется
`tests/contract/test_tool_envelope_contract.py`.
`impact`/`alternatives`/`hint` опциональны: `None` — малозначимый инструмент или
отсутствие подсказки, а не ошибка. `status` — `ok | error | unavailable | denied`;
`not_found` даёт `unavailable`, `unauthenticated`/`forbidden` — `denied`.
Разметка критичности (`required | optional | side-effect`) обязательна для
каждого нового инструмента и живёт в `TOOL_CRITICALITY`
(`src/bootstrap/tools/tool_catalog.py`); server-side аргументы предложения
формируются на сервере. HITL-инструменты (`propose_support_issue` при
включённом GitHub-publisher, write/destructive MCP) объявлены в `interrupt_on`:
LangGraph прерывается до записи, executor создаёт durable `Proposal`, UI
принимает решение, `ResumeRunUseCase` возобновляет граф. Inbox-заметка памяти
(`propose_memory_note`) входит в `HITL_EXEMPT_SIDE_EFFECTS` и подтверждается
отдельным действием. Инструмент сам данные не мутирует.
Подробности — [durable HITL](./src_application_hitl.md).

## Тесты

- `tests/unit/agent_core/` — сборка, порядок middleware,
  fallback, наследование deps/инструментов (без `defer_loading`), бюджеты;
- `tests/unit/agent_core/test_prompt_caching_middleware.py` — режимы и
  семейства prompt caching, TTL/порог, system/tools, ключ OpenAI, opt-in
  пользовательского префикса, fail-open и замена слота deepagents;
- `tests/unit/bootstrap/test_prompt_caching_wiring.py` — harness-секции,
  рекурсивная раздача middleware саб-агентам и привязка в composition root;
- `tests/unit/agent_core/test_product_agent.py` — общий агент, HITL после
  раскрытия скиллом, `tool_search` при MCP-выключателе;
- `tests/unit/agent_core/test_context_budget.py` — общий backend графа и
  суммаризатора, token-aware суммаризация, context editing и сохранение
  HITL-результатов;
- `tests/unit/agent_core/test_anchor_index.py` — детерминированный
  AnchorIndex, лимиты, дедупликация и три блока сводки без перефразирования
  якорей LLM;
- `tests/unit/agent_core/test_summarization_compaction.py` — lean/legacy хвост,
  clamp-бюджет, защита последних HumanMessage, стабы ToolMessage и media,
  memoryFlush и prepare ahead (устаревание/ошибки/изоляция/LRU);
- `tests/unit/agent_core/test_memory_flush_note.py`,
  `tests/unit/infrastructure/test_memory_flush_adapter.py`,
  `tests/unit/bootstrap/test_memory_flush_wiring.py` — заметка, inbox-адаптер
  (owner, сканер C1, лимит, ошибки без PII) и feature-gated проводка;
- `tests/unit/agent_core/test_critical_rubric.py` — матрица триггеров,
  фиксированная рубрика, ревизия при `max_iterations=2`, деградация грейдера,
  HITL/resume, флаг, шаг бюджета и отсутствие PII в логах;
- `tests/unit/agent_core/test_checkpoint_durability.py` — конфиг/env durability,
  проброс во все вызовы графа и субагентов, барьер закрытия потока, ошибка
  записи checkpoint и пауза HITL без `completed`/`awaiting_decision`;
- `tests/unit/agent_core/test_subagent_usage.py` — usage субагентов в ledger:
  tools/native, дедупликация `messages`+`values`, разные provider/model;
- `tests/unit/infrastructure/test_usage_ledger.py` — бакеты, price hook,
  дедупликация по id/хэшу usage и немедленная пометка `token_budget`;
- `tests/unit/test_subagent_usage_accounting.py` — сумма usage субагента в
  `run.terminal.usage`/`RunMetrics`, деградация `max_total_tokens` и сохранение
  root-стоимости родителя;
- `tests/unit/agent_core/` — retry-классы, capabilities, декларативные
  саб-агенты; `test_subagents.py` — собственная модель субагента по
  `provider`/`model_params` против `default_model` родителя;
- `tests/contract/test_tool_envelope_contract.py` — единый набор ключей
  dict/строковых envelope (`ok`/`degraded`/отказ/`operation_error`/MCP/
  `loop_detected`);
- `tests/unit/test_registry_and_ui_orchestration.py` — продуктовые спеки;
- `tests/unit/test_loop_guard.py` — порог, ключи и полный envelope
  `loop_detected`;
- `tests/unit/agent_core/test_gearshift_middleware.py` — CognitiveGearshift:
  активация/no-op, плановые сдвиги с dwell/лимитом, Semantic Circuit Breaker
  без классификатора, JSON-состояние и реальный граф с подменой модели/
  `reasoning_effort`; `tests/unit/agent_core/test_reasoning_middleware.py` —
  приоритет `gearshift_effort`, `auto`/пусто и capability-проверка;
- `tests/unit/test_degraded_signal.py`, `test_run_executor.py` — деградация и
  goal-predicate.
