# src/agent_core/agents — движок и middleware для `create_deep_agent`

Принцип пакета: **«модули определяют, builder создаёт, composition root связывает,
agent factory принимает»**.

```text
src/agent_core/agents/
├── settings.py       # AgentSpec / PreActionReviewerSpec / AsyncSubAgentSpec / AgentCapabilities + AgentRuntimeConfig
├── middlewares/      # фабрики middleware + helpers (degraded, _retry_compat, _labels)
│   ├── steering.py            # ModelSteeringMiddleware: очередь сообщений на каждом вызове модели
│   ├── tool_error.py          # ToolErrorMiddleware: маскирование PII + лог
│   ├── tool_retry.py          # ToolRetryMiddleware: allow-list + классы ошибок
│   ├── attempts.py            # ToolAttemptMiddleware: номер попытки внутри retry
│   ├── model_retry.py         # ModelRetryMiddleware
│   ├── model_fallback.py      # ModelFallbackMiddleware (+ validate_fallback_privacy)
│   ├── prompt_caching.py      # PromptCacheMiddleware: system/tools Anthropic + prompt_cache_key OpenAI
│   ├── anchor_index.py        # AnchorIndexExtractor: детерминированные якоря сжимаемой истории
│   ├── compaction_control.py  # ручное сжатие /compact [focus]: директива, ContextVar исхода, безопасная граница
│   ├── memory_flush.py        # MemoryFlushPort + компактная заметка pre-compaction flush
│   ├── summarization.py       # SummarizationMiddleware (deepagents, backend offload + manual /compact)
│   ├── context_editing.py     # ContextEditingMiddleware (очистка старых ToolMessage/аргументов)
│   ├── context_budget.py      # пороги контекста от окна модели и общий token counter
│   ├── decision_models.py     # обёртки ModelRouter/AutoMode: fail-open/fail-closed
│   ├── critical_rubric.py     # CriticalRubricMiddleware: рубрика после критической мутации
│   ├── pre_action_review.py   # PreActionReviewMiddleware: ревью триггерных tool call до HITL
│   ├── durable_subagents.py   # DurableSubAgentMiddleware: пять async-инструментов и доставка исходов
│   ├── human_in_the_loop.py   # HumanInTheLoopMiddleware
│   ├── model_call_limit.py    # ModelCallLimitMiddleware
│   ├── budget_finalize.py     # предупреждение + synthesis без tools до лимита
│   ├── loop_guard.py          # блокировка повторяющихся tool+args
│   ├── tool_call_limit.py     # ToolCallLimitMiddleware
│   ├── todo_list.py           # TodoListMiddleware
│   ├── tool_policy.py         # AgentToolPolicyMiddleware
│   ├── degraded.py            # ContextVar с причиной деградации
│   └── _retry_compat.py       # минимальные retry-предикаты (без копии цикла)
├── builders.py       # build_middlewares / main / subagent / reviewer
├── async_subagents.py  # AsyncSubAgentSpec, SubagentTaskPort и DTO ядра
├── pre_action_review_wiring.py  # сборка изолированного графа ревьюера и middleware
├── usage_ledger.py   # ContextVar-мост usage вложенных графов
├── text.py           # извлечение финального текста состояния графа
└── factory.py        # create_deep_agent_graph(), build_agent() -> AgentHandle
```

## Durable async-делегирование

`AsyncSubAgentSpec` (`async_subagents.py`, определение в `settings.py`)
описывает фонового воркера: `workspace_access`, `update_strategy`,
`deadline_sec`, `middleware_profile`, `sandbox_side_effect_tools`. Валидатор
запрещает `interrupt_on`, вложенных async-саб-агентов, `allow_user_mcp=True`,
продуктовые write-инструменты (`capabilities.side_effect_tools`) и инструменты
`task`/`task_*`/`*_async_task`. `sandbox_side_effect_tools` — явный allow-list
side-effect инструментов sandbox-задачи (например, `render_chart`,
`export_table`, `execute`): они остаются в `side_effect_tools` для ретраев,
loop guard и HITL-политики, но не считаются продуктовой записью. Синхронный
контур (`task`/`task_*`) удалён: `HarnessProfile` всегда собирается с
`general_purpose_subagent.enabled=False`, поэтому модель видит только
async-делегирование, а без `async_subagents` — ни одного инструмента
делегирования.

`DurableSubAgentMiddleware` (`middlewares/durable_subagents.py`) публикует пять
инструментов (`start_async_task`, `check_async_task`, `update_async_task`,
`cancel_async_task`, `list_async_tasks`) без полей идентичности и работает через
порт `SubagentTaskPort`. Исходы доставляются в `abefore_model` как
`HumanMessage` с id `subagent:{task_id}:{generation}` и метаданными
`add_notification_metadata(source='async_subagent')`; текст результата
изолирован `isolate_untrusted_block`. Состояние `subagent_deliveries`
(`merge_max_generation`) дедуплицирует доставку, ACK уходит в `aafter_agent` и
на следующем шаге. Правила промпта берутся из `PromptRegistry`
(`async_subagents.rules`, шаблон `system/async_subagents.md`).

Агент с `AsyncSubAgentSpec` или непустым `capabilities.async_subagents` требует
`checkpoint_durability='sync'`: явная сборка с `async`/`exit` падает, а
`checkpoint_durability_of` проверяет флаг `requires_sync_checkpoint` на границе
исполнения. Глобальный дефолт durability не меняется; при неявной сборке
(`config=None`) `resolve_build_runtime` даёт такой спеке `sync`, не подменяя
явно переданный `async`/`exit`. Durable- и local-адаптеры порта живут в
`src/infrastructure/agent_runtime/`; связывание — composition root.

## Разделение ответственности

1. **Middleware-модули** экспортируют `create_*_middleware(...)`. Готовых
   глобальных экземпляров нет: каждая фабрика создаёт свежий объект.
2. **`builders.py`** собирает упорядоченный стек по `AgentCapabilities` и
   `MiddlewareDependencies`; для async-воркеров и ревьюеров есть отдельные
   сборщики, чтобы они не копировали политики родителя.
3. **Composition root** (`src/bootstrap/factories/assembly.py`) подключает инструменты и
   `MiddlewareDependencies`, а `AgentRegistry` кэширует `AgentHandle`.
4. **`factory.py`** передаёт стек и нативные параметры `backend=`,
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
  `capabilities.context_editing=True` и известном
  `model.profile['max_input_tokens']`), `Think` (при явном
  `capabilities.think`; сохраняет бюджеты `config/harness.toml`),
  `ModelCallLimit` + `BudgetFinalize` + `ToolCallLimit` + `LoopGuard`,
  `ModelFallback` (внешний) + `ModelRetry` (внутренний), `ToolError` (внешний)
  + `ToolRetry` (внутренний) + `ToolAttempt`, `ToolScreening` (при
  `deps.screening`, до HITL), кастомный `HumanInTheLoop` или инспекционный,
  `AgentToolPolicy`, `capabilities.extra_middleware`,
  `DurableSubAgentMiddleware` (при непустом `capabilities.async_subagents`),
  `deps.extra_middleware`, затем `CriticalRubric` и `PreActionReview`
  (добавляются фабрикой после builder'а). Для новых middleware этот порядок
  сохраняется только внутри их общего блока;
- **effective-порядок** после сборки `create_deep_agent` 0.7.53 (контракт
  `tests/contract/test_agent_middleware_order.py`): deepagents сам строит core,
  заменяет совпавшие по `.name` слоты на месте, вставляет остальные новые
  middleware сразу после последнего core-слота и только затем добавляет
  profile/skills/tail:
  1. `FilesystemMiddleware`;
  2. `_ParentNotifierMiddleware`;
  3. `SummarizationMiddleware` (наш replacement остаётся в этом core-слоте);
  4. `PatchToolCallsMiddleware`;
  5. новые custom-middleware в builder-порядке (`ModelSteering`, `TodoList`,
     `ContextEditing`, `ModelCallLimit`, `BudgetFinalize`, `ToolCallLimit`,
     `LoopGuard`, `ModelFallback`, `ModelRetry`, `ToolError`, `ToolRetry`,
     `ToolAttempt`, `ToolScreening`, кастомный `HumanInTheLoop` без
     base-слота, `AgentToolPolicy`, `extra_middleware`,
     `DurableSubAgentMiddleware`, `deps.extra_middleware`, `CriticalRubric`,
     `PreActionReview`);
  6. profile extra-middleware: `ToolSchemaSanitizerMiddleware`,
     `ReasoningProtocolMiddleware`, `ReasoningContentPassbackMiddleware` (когда
     семейство требует passback), `ThinkMiddleware` (наше replacement остаётся
     здесь даже при builder-позиции выше), `ReasoningEffortMiddleware`;
  7. `SkillsMiddleware` (при непустом `capabilities.skills`; контент —
     [src_agent_core_skills](src_agent_core_skills.md));
  8. prompt-caching slot `AnthropicPromptCachingMiddleware` (встроенный
     deepagents заменён нашим `PromptCacheMiddleware` по `.name`);
  9. `MemoryMiddleware` (при `capabilities.memory`);
  10. `HumanInTheLoopMiddleware` (при `interrupt_on`; replacement на месте);
  11. `UnsupportedContentMiddleware`;
  12. `ModelRefusalMiddleware`;
  13. `_ToolExclusionMiddleware` (последним, если у профиля есть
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
  фабрику, поэтому получают middleware, а ревьюеры, async-воркеры и агенты без
  политики — нет. `AgentHandle.middleware` показывает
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

### Предварительное ревью действия до HITL

- `PreActionReviewPolicy` (`AgentCapabilities.pre_action_review`) — неизменяемая
  политика спеки: `trigger_tools`, имя `reviewer` из
  `AgentCapabilities.pre_action_reviewers`, `max_revisions` (`0..2`, дефолт 1)
  и `timeout_sec` (дефолт 60). `agent_core` не знает продуктовых имён: связь
  «триггерные инструменты → ревьюер» задаётся спекой; в текущих платформенных
  спеках (`assistant`, `support_assistant`, `research_assistant`)
  `pre_action_review` не подключён, поэтому generic-механизм доступен, но по
  умолчанию неактивен.
- `PreActionReviewerSpec` (`AgentCapabilities.pre_action_reviewers`) — спека
  изолированного ревьюера: `description`, `middleware_profile='reviewer'`,
  `inherit_tools`/`inherit_tool_names`. Ревьюер не публикуется как инструмент
  делегирования и не получает checkpointer/store родителя; его промпт
  загружается из md-шаблона `system/subagents/.../<stem>.md`.
  `inherit_tool_names` — allow-list read-only инструментов родителя при
  `inherit_tools=True`; пустой кортеж означает «не наследовать ничего».
  Side-effect/interrupt-инструменты запрещены валидатором и runtime-фильтром
  `_inherited_tools` (даже при `model_copy`/инъекции); наследование снимает
  `extras['defer_loading']` с копии инструмента, так как ревьюер не получает
  родительский `ToolSearchMiddleware`.
- `pre_action_review_wiring.py` собирает middleware ревьюера по
  `middleware_profile`, его модель (`provider`/`model_params` или модель
  родителя) и fallback-модели из его `capabilities.fallback_providers`; при
  смене провайдера чужие fallback-модели родителя не наследуются. Граф
  ревьюера компилируется один раз
  (`create_agent(response_format=ReviewReport)`) и получает `recursion_limit`
  по `step_budget` своего графа.
- `PreActionReviewMiddleware` работает в `awrap_model_call` (до
  `HumanInTheLoopMiddleware.after_model` и `interrupt()`): ответ без триггерных
  вызовов возвращается как есть; триггерные вызовы проверяются одним вызовом
  `ReviewReport(verdicts=[ReviewVerdict(verdict=OK|RISK, findings, evidence_refs)])`.
  `OK` возвращает ответ; `RISK` при остатке `max_revisions` повторяет модель с
  временной историей «черновик + ToolMessage с замечаниями по каждому вызову»
  (черновик не попадает в постоянные сообщения); исчерпание ревизий передаёт
  последнее предложение в HITL с замечаниями.
- Таймаут, ошибка или несовпадение числа вердиктов не считаются `OK`: запись
  получает `verdict=UNVERIFIED`, `status=failed` и
  `findings=['Проверка не выполнена']`. Тексты замечаний и аргументов в логи не
  пишутся.
- Изоляция потоков: вызовы модели и вложенный граф ревьюера выполняются под
  тегом `nostream` (плюс собственный namespace вложенного графа), поэтому
  черновые токены и draft `tool.start`/`tool.result` не попадают в
  родительский `messages`-поток; финальный ответ узла модели отдаётся как
  обычно. Расход токенов ревьюера добавляется в `UsageLedger` родительского
  запуска (`scope='subagent'`).
- Вердикт фиксируется `ExtendedModelResponse(command=Command(update={...}))` в
  состоянии графа `pre_action_reviews` под ключом
  `tool_call_id:<sha256(tool_name + canonical_args)>`; проекция исполнителя
  переносит его в `Proposal.evidence['review']` по отпечатку, не полагаясь на
  порядок `action_requests`. `after_sha256` хранит хэш проверенного текста:
  пользовательская правка в HITL помечается как относящаяся к прежней версии и
  не наследует вердикт автоматически.
- Resume после HITL повторяет только HITL-узел: `awrap_model_call`,
  следовательно и ревьюер, заново не вызываются; approve/reject/edit не
  запускают повторную проверку.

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
  `AgentHandle.ainvoke/astream` передают общий `checkpoint_durability_of(handle)`
  в LangGraph; строковые литералы режима вне `settings.py` не дублируются.
- Агент с `requires_sync_checkpoint` (сам `AsyncSubAgentSpec` или родитель с
  непустым `capabilities.async_subagents`) обязан использовать `sync`; явная
  сборка с `async`/`exit` падает, а при `config=None` `resolve_build_runtime`
  даёт `sync`; глобальный дефолт `async` не меняется.
- `AgentHandle.astream` в `finally` закрывает поток графа (`aclose`), поэтому
  ранний выход потребителя тоже запускает барьер фоновых checkpoint-записей
  LangGraph. Барьер и терминальные статусы исполнителя — в
  [src_infrastructure_agent_runtime](./src_infrastructure_agent_runtime.md).

### Бюджет контекста

- Backend агента выбирается один раз в `build_agent`:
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
- Вложенный ревьюер не наследует `context_window`, `reasoning_capability` и
  `summarization_model` родителя (`_resolve_reviewer_deps` очищает их):
  его окно и capability относятся к его собственной модели. Async-воркер
  собирается как отдельный корневой агент со своим handle и окном модели.
- Поля объявлены в `AgentCapabilities` и `CapabilityDefaults` и переносятся
  `resolve_with_runtime`; валидация требует
  `summarization_keep_fraction < summarization_trigger_fraction` и `keep >= 1`.
  Значения по умолчанию не дублируются в `config/agents.toml`.

### Cache-aware compaction, AnchorIndex и tail_mode

- **AnchorIndex.** `AnchorIndexExtractor` (`middlewares/anchor_index.py`,
  чистый Python без LLM) до вызова суммаризатора регулярками извлекает из
  сжимаемой части истории: UUID и именованные идентификаторы сущностей
  (`proposal_id`, `conversation_id`, `goal_id`, `trigger_id`, `skill_id`),
  VFS/S3-пути (`/skills/`, `/memory/`, `/memories/`, `/product-memory/`,
  `/input/`, `/conversation_history/`, `users/<id>/...`), URL, коды
  ошибок/`snake_case` и числовые ограничения (даты, единицы, лимиты).
  Результат дедуплицирован, сортируется по категории и значению, ограничен
  `200` якорями/`300` символами на якорь/`12000` символами блока и
  детерминированно помечает обрезку.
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

- **Ручное сжатие (`/compact [focus]`) и оценка контекста.**
  - Контракт передачи: в пользовательском тексте запуска допускается префикс
    `'/compact [focus]\n<обычный запрос>'` (`src/application/runs/compaction.py`).
    Исполнитель (`executor.py`) разбирает префикс только на обычном новом ходе
    (не на `resume_from_checkpoint` и не на HITL `resume`), снимает строку
    `/compact` перед отправкой запроса модели и передаёт директиву
    `configurable['manual_compaction'] = {'request_id': run_id, 'focus': focus}`.
    Текст `focus` нормализуется (до 300 символов, без управляющих символов) и
    **никогда не попадает в логи, метрики и события** (в событиях только флаг
    `focus_applied: bool`).
  - Изоляция недоверенного фокуса: `compaction_control.build_compaction_focus_addendum`
    оборачивает `focus` через `isolate_untrusted_block('compaction_focus', ...)`
    и добавляет его уже **после** форматирования `summary_prompt` (через
    `ContextVar`, без мутации общего `self._lc_helper.summary_prompt` и без
    краша на `{`/`}`). При заданном `focus` готовый черновик `prepare_ahead`
    игнорируется.
  - Безопасная граница и защита от повторов: `ContextEditSummarizationMiddleware`
    выполняет ручное сжатие только если история оканчивается реальным
    `HumanMessage` и все пары `AIMessage.tool_calls`/`ToolMessage` сбалансированы
    (иначе исход `skipped_unsafe_boundary`). Новый ход (включая вложения)
    всегда остаётся в сохранённом хвосте; точка отсечения выверяется через
    `_find_safe_cutoff_point`. При отсутствии сжимаемых ходов (короткая история
    или только прошлая сводка) возвращается `skipped_short_history`. Защита от
    повторов (внутри multi-step tool loop и после рестарта/checkpoint-reload)
    держит `request_id` и в ограниченном LRU middleware (`256`), и в
    `summary_message.additional_kwargs['manual_compaction_request_id']` внутри
    `_summarization_event` (`skipped_duplicate`).
  - Восстановление и инварианты: сбой вызова суммаризации при ручном сжатии
    не ломает ход и не портит состояние — пишется исход `failed` с машинным
    `error_code` и выполняется штатный вызов модели. Сжатие не мутирует
    состояние вне compaction и не восстанавливает отброшенные модельные мысли
    (`_drop_bound_reasoning` сохраняется).
  - Разделение оценки контекста и расхода запуска: `UsageLedger` ведёт
    накопленный расход запуска (`usage`) отдельно от последнего достоверного
    корневого вызова (`latest_context`: `input_tokens`, `context_window`
    фактической модели, `cache_read_tokens`, `provider`, `model`).
    Неизвестные поля остаются `None` и не считаются нулём (явный `cache_read=0`
    от провайдера сохраняется как `0`). Вызовы ревьюера, `seed_root_usage` и
    чанки `lc_source='summarization'` не перезаписывают `latest_context` и не
    утекают в пользовательский стрим `message.delta`/`reasoning.delta`.
    Итоговый снимок публикуется в `run.terminal.context` (`RunContextPayload`),
    включая HITL-паузу (`awaiting_decision`), и восстанавливается после reload
    через `watch_state.restore_terminal_view`; UI-индикатор инспектора контекста
    и черновик `/compact` используют этот снимок.
  - Явные ограничения и границы:
    - Вызов модели суммаризации (и автоматический, и ручной `/compact`, включая
      agent-prompt reuse) идёт под `langsmith:nostream`, но его ответ передаётся
      в `UsageLedger` запуска через `summary_usage_scope` (`source=('summarization', seq)`),
      поэтому токены суммаризации учитываются в `run.terminal.usage`, `cost_usd`,
      `max_total_tokens` и `max_cost_usd`, но не перезаписывают `latest_root_context`
      (`run.terminal.context`). Если провайдер суммаризатора не возвращает
      `usage_metadata`, добавить точную оценку стоимости невозможно; при отдельном
      более дешёвом профиле суммаризатора общий `cost_usd` оценивается консервативно
      по тарифу корневой модели, не занижая `max_cost_usd`.
    - Первая строка пользовательского ввода `'/compact [focus]\n<запрос>'`
      сохраняется в `app.messages` (история чата, share-ссылка и заголовок
      первого хода), но `focus` не попадает в логи, метрики и payload
      `run.terminal.context`.
    - При сбое выгрузки истории в backend (`file_path=None`) сырые сообщения
      остаются в checkpoint (о чём честно говорит `[RECOVERY_HINT]`), а сжатие
      окна считается выполненным (`compacted`).
    - `resume_from_checkpoint=True` не переразбирает `/compact`, чтобы не
      сжимать незавершённый/небезопасный ход повторно; перед ручным сжатием в
      async-пути (`manual_compaction.py`) выполняется штатный `memoryFlush`, а
      хук фокуса покрывает и `_format_summary_prompt`, и
      `_overflow_retry_prompt`.

### Мелкие инварианты

- `AgentSpec.name` ограничен `^[a-z0-9_\-]+$`: имя входит в имя графа и теги
  спанов; `AsyncSubAgentSpec.name` дополнительно допускает точку для внутреннего
  id `subagent.<name>`.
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
- Ссылки `AgentCapabilities.pre_action_reviewers -> PreActionReviewerSpec ->
  AgentSpec` и `AgentCapabilities.async_subagents -> AsyncSubAgentSpec ->
  AgentSpec` разрешаются `model_rebuild()` в конце `settings.py`; при изменении
  моделей не забывай про этот вызов.
- Синхронный слой удалён: `SubAgentSpec`, `DelegationSection`, `subagent_mode`,
  `general_purpose_subagent`, `subagent_capabilities`,
  `subagent_recursion_limit`, `max_subagent_depth` и `[subagent_prompts]` в
  `config/agents.toml` не существуют. Пустой ответ графа задаёт
  `text.EMPTY_RESULT_MESSAGE`.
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
  `config/agents.toml` задаёт только пол `recursion_limit`, а не магическую
  константу; env-дубля в `environment/.env.local.sample` нет.
- Жёсткие предохранители: `recursion_limit`, `model_call_limit`,
  `tool_call_limit` (`limit_exit_behavior`). Дефолты бюджетов: у основного
  агента `model_call_limit=100`, `tool_call_limit=200`,
  `loop_guard_threshold=10`; ревьюер объявляет явные `model_call_limit=15`,
  `tool_call_limit=10`, async-воркеры — `30/25`.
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
- Расход дочерних `subagent`-запусков не прибавляется к строке родителя и
  агрегируется по `root_run_id` (см.
  [src_application_subagent_tasks](./src_application_subagent_tasks.md)).

## Ретраи

- `ToolRetryMiddleware` получает allow-list `capabilities.retryable_tools`
  (только идемпотентное чтение; в платформенной конфигурации —
  `search_memory`, `fetch_public_document`, `search_public_web`,
  `search_product_docs`, `get_run_diagnostics`, `session_search`).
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
(`src/bootstrap/factories/prompt_caching.py`), ревьюеры и async-воркеры —
через `with_prompt_cache_subagents` в `extra_middleware` своих capabilities.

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
  `memory_context` и пользовательские данные не получают `cache_control`.
  Opt-in помечает только завершённый `AIMessage`-блок как границу
  пользовательского префикса и никогда не помечает `HumanMessage`.
- Ошибка определения модели или построения запроса — fail-open: `WARNING` с
  `error_type` без payload, обработчик получает исходный запрос. Настройки
  берутся из `ProviderHarnessSection` выбранной модели; санитизация
  `ModelFallbackMiddleware` при смене модели продолжает действовать, а
  middleware применяет стратегию к фактической модели попытки.

## Pre-action ревьюер и удаление sync-делегирования

Синхронный слой (`agents/subagents.py`, `delegation_events.py`,
`middlewares/subagents.py`, `SubAgentSpec`, `task`/`task_*`) удалён. Граф
`create_deep_agent` не получает `subagents=`, а `HarnessProfile` всегда
строится с `general_purpose_subagent.enabled=False`, поэтому `task` не
появляется даже в обход спек. Legacy-события `delegation.*` остаются в
каталоге только для чтения старых журналов; `delegation.interrupt` —
`reserved` без producer.

- `PreActionReviewerSpec` (`AgentCapabilities.pre_action_reviewers`) — спека
  изолированного ревьюера до HITL: `description`, `middleware_profile`,
  `inherit_tools`/`inherit_tool_names`. Он не публикуется как инструмент
  делегирования и не получает checkpointer/store родителя.
- `inherit_tool_names` — allow-list инструментов родителя при
  `inherit_tools=True`; пустой кортеж означает «не наследовать ничего».
  Side-effect/interrupt-инструменты запрещены валидатором и runtime-фильтром
  `_inherited_tools` (по `capabilities.side_effect_tools` + `interrupt_on`,
  даже при `model_copy`/инъекции). Наследование снимает
  `extras['defer_loading']` с копии инструмента: deferred-флаг — представление
  родителя, а ревьюер не получает родительский `ToolSearchMiddleware`.
- `pre_action_review_wiring.py` собирает собственные middleware ревьюера по
  `middleware_profile`, его модель (`provider`/`model_params` или модель
  родителя) и fallback-модели из его `capabilities.fallback_providers`; при
  смене провайдера чужие fallback-модели родителя не наследуются. Граф
  ревьюера компилируется один раз (`create_agent(response_format=ReviewReport)`)
  и получает `recursion_limit` по `step_budget` своего графа.
- Промпт ревьюера загружается из md-шаблона `system/subagents/.../<stem>.md`;
  runtime-override промптов (`[subagent_prompts]`) удалён вместе с sync-слоем.
- Async-воркеры (`AsyncSubAgentSpec`) собираются обычным `build_agent` как
  скрытые корневые агенты; они не создают HITL, вложенных делегирований и
  получают лимиты `30/25`. Их результат доставляется durable-протоколом
  `DurableSubAgentMiddleware`, а не `task_*`.

### Учёт usage вложенных графов

- Исполнитель привязывает к запуску `UsageLedger`
  (`src/infrastructure/agent_runtime/usage.py`) через `ContextVar`-мост
  `bind_usage_ledger`/`reset_usage_ledger` из `agents/usage_ledger.py`; сброс
  идёт в `finally`, поэтому следующий запуск в том же контексте не видит чужой
  ledger. Родительская проекция и pre-action ревьюер пишут в один ledger;
  дедупликация — по стабильному `message.id` либо хэшу usage, поэтому поток
  `messages`, снимок `values` и финальное состояние не удваивают токены.
- `GraphPreActionReviewer` извлекает `usage_metadata`/`token_usage` сообщений
  ревьюера и передаёт их с его provider/model (`scope='subagent'`). Токены
  раскладываются по бакетам `(provider, model)`; root-токены родителя
  учитываются отдельно для его стоимости. `max_total_tokens` проверяется и при
  добавлении usage ревьюера: превышение сразу помечает запуск
  `degraded(token_budget)`.
- Async-воркеры — отдельные durable-запуски `app.runs`: их usage остаётся в
  собственных метриках дочернего запуска и агрегируется по `root_run_id`
  (`tests/integration/test_postgres_subagent_usage.py`), а не прибавляется к
  строке родителя.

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
`/skills/user/` монтируются `assistant`, его pre-action ревьюеру и
async-воркерам (не support/research/curator).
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
  проброс во все вызовы графа, барьер закрытия потока, ошибка записи
  checkpoint и пауза HITL без `completed`/`awaiting_decision`;
- `tests/unit/agent_core/test_usage_ledger_bridge.py` — привязка/восстановление
  run-scoped ledger и учёт usage ревьюера в бакете его модели;
- `tests/unit/infrastructure/test_usage_ledger.py` — бакеты, price hook,
  дедупликация по id/хэшу usage и немедленная пометка `token_budget`;
- `tests/unit/agent_core/test_pre_action_review.py` — generic-гейт до HITL:
  триггеры, ревизии, изоляция потока, отпечаток/привязка к proposal, таймаут
  как `UNVERIFIED`, отсутствие повторного ревью после resume;
- `tests/unit/agent_core/test_pre_action_reviewer_wiring.py` — наследование
  read-only инструментов, fallback-модели и изоляция зависимостей ревьюера;
- `tests/unit/agent_core/test_manual_compaction.py` — `/compact [focus]`,
  безопасная граница, защита от повторов, ошибки и учёт summary-usage;
- `tests/unit/agent_core/test_async_subagents.py`,
  `test_durable_subagent_middleware.py` и `test_durable_subagent_continuation.py` —
  `AsyncSubAgentSpec`, пять async-инструментов, доставка/ACK и
  `sync`-durability;
- `tests/contract/test_sync_subagents_disabled.py` — удалённые sync API/модули,
  отсутствие `task`/`task_*` в графах, сохранность async-делегирования и
  pre-action review;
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
