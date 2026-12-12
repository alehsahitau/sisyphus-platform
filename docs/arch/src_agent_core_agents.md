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
│   ├── summarization.py       # SummarizationMiddleware
│   ├── human_in_the_loop.py   # HumanInTheLoopMiddleware
│   ├── model_call_limit.py    # ModelCallLimitMiddleware
│   ├── budget_finalize.py     # предупреждение + synthesis без tools до лимита
│   ├── loop_guard.py          # блокировка повторяющихся tool+args
│   ├── tool_call_limit.py     # ToolCallLimitMiddleware
│   ├── todo_list.py           # TodoListMiddleware
│   ├── subagents.py           # SubAgentMiddleware (deepagents)
│   ├── tool_policy.py         # AgentToolPolicyMiddleware
│   ├── degraded.py            # ContextVar с причиной деградации
│   └── _retry_compat.py       # локальные retry-утилиты LangChain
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

## Порядок middleware

Хуки `before_*` идут сверху вниз, `after_*` — снизу вверх, `wrap_*` образуют
матрёшку (первый — внешний). Порядок в `build_middlewares`:

1. `ModelSteeringMiddleware` — только при подключённой очереди запуска
   (`deps.steering_queue`); стоит первым, чтобы читать очередь один раз на
   вызов модели, а не на каждую внутреннюю попытку ретрая. Механика доставки —
   [src_application_runs](./src_application_runs.md);
2. `TodoListMiddleware` — модифицирует system prompt и добавляет `write_todos`;
3. `SummarizationMiddleware` — при `capabilities.summarization=True` заменяет
   встроенный суммаризатор по `.name`;
4. `ThinkMiddleware` — при явном `capabilities.think` заменяет профильный,
   сохраняя бюджеты текущей секции `config/harness.toml` (флаг меняет только
   включение, а не лимиты вызовов и символов);
5. кастомный `SubAgentMiddleware` из `deps.custom_subagent_middleware`;
6. `ModelCallLimitMiddleware` + `BudgetFinalizeMiddleware` +
   `ToolCallLimitMiddleware` + `LoopGuardMiddleware` — жёсткие лимиты,
   мягкий synthesis до лимита и защита от циклов;
7. `ModelFallbackMiddleware` (внешний) + `ModelRetryMiddleware` (внутренний);
8. `ToolErrorMiddleware` (внешний) + `ToolRetryMiddleware` (внутренний), сразу
   за ним `ToolAttemptMiddleware` — снаружи видна только последняя попытка;
9. `HumanInTheLoopMiddleware` — кастомный из `deps` или для инспекции;
10. `AgentToolPolicyMiddleware` — фильтрация ФС и `execute` по агенту;
11. `capabilities.extra_middleware`.

`create_deep_agent` сам включает `FilesystemMiddleware`, `SubAgentMiddleware`,
`SkillsMiddleware` (при непустом `capabilities.skills`; контент —
[src_agent_core_skills](src_agent_core_skills.md)), `MemoryMiddleware`,
`PatchToolCallsMiddleware` и `HumanInTheLoopMiddleware`; сборщики не
воспроизводят этот стек вручную, а заменяют нужные элементы по `.name`.

### Мелкие инварианты

- `AgentSpec.name` ограничен `^[a-z0-9_\-]+$`: имя входит в имя графа, теги спанов
  и `task_<name>`.
- `ToolCallLimitMiddleware` принимает `'continue' | 'error'`, а
  `ModelCallLimitMiddleware` — `'end' | 'error'`; маппинг `'end' -> 'continue'`
  выполняется в `build_middlewares`.
- Необязательные аргументы `create_deep_agent` (`response_format`,
  `context_schema`, `checkpointer`, `store`) передаются только при `is not None`,
  чтобы не затирать внутренние дефолты.
- Рекурсивная ссылка `AgentCapabilities.subagents -> SubAgentSpec -> AgentSpec`
  разрешается `model_rebuild()` в конце `settings.py`; при изменении моделей не
  забывай про этот вызов.
- Описание инструмента делегирования, тег спанов и сообщение пустого ответа
  вынесены в `[delegation]` (`config/agents.toml`).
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
  `entry + steps_per_turn * (model_call_limit + 1) + tool_call_limit + 1`, где
  `steps_per_turn = 1 + before_model + after_model`. Действует
  `max(config_floor, required)`; повышение пишется в лог с составом графа.
  `config/agents.toml` задаёт только пол (`recursion_limit`,
  `subagent_recursion_limit`), а не магическую константу; env-дубля в
  `environment/.env.local.sample` нет.
- Жёсткие предохранители: `recursion_limit`, `model_call_limit`,
  `tool_call_limit` (`limit_exit_behavior`).
- Мягкий выход из цикла: `BudgetFinalizeMiddleware` ставится сразу после
  `ModelCallLimitMiddleware`, читает `run_model_call_count` из state и на
  `budget_warn_fraction` (по умолчанию 0.75) подмешивает эфемерное
  предупреждение, а на предпоследнем вызове снимает `tools`/`tool_choice` и
  просит synthesis-итог. Лимитер остаётся жёстким backstop'ом; такой run
  завершается `degraded(budget_finalize)`.
- `LoopGuardMiddleware` считает `(agent_scope, thread_id, run_id, tool,
  sha256(args))` и на пятом одинаковом вызове возвращает модели envelope
  `loop_detected` вместо исполнения; `agent_scope` не даёт повторам саб-агента
  расходовать счётчик родителя; run получает `degraded(stuck_loop)`, а `BudgetFinalizeMiddleware`
  на следующем вызове модели снимает инструменты. Второй счётчик — тот же
  ключ без аргументов с порогом `loop_guard_threshold * 3` — ловит вариативные
  циклы («тот же инструмент, другие args»). Side-effect инструменты
  (`propose_*`, `execute`) guard не блокирует.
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
- `middlewares/_retry_compat.py` повторяет retry-утилиты LangChain 1.4
  (`calculate_delay`, `default_retry_on`, `should_retry_exception`), чтобы не
  импортировать приватный `langchain.agents.middleware._retry`.

## Саб-агенты

`subagents.py` не импортирует `factory` в рантайме: `build_agent_at_depth`
передаётся параметром `build_agent`, что разрывает цикл `factory ↔ subagents`.

- Граф саб-агента компилируется один раз при сборке инструмента `task_<name>`,
  а не на каждый вызов делегирования.
- Guard по глубине строгий (`depth >= max_subagent_depth`); при `0`
  делегирование отключено. Дубли `delegation_tool_name` отвергаются.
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
  `reviewer` не может наследовать side-effect/`execute` (валидатор):
  наследование — только allow-list ∩ read-only.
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
  возвращается только финальный текст. Тег спанов — `[delegation].tag`.
- Нативный `CompiledSubAgent` оборачивается в `_wrap_compiled_subagent`:
  `_invoke_async` читает субагента `astream(stream_mode=['messages','values'])`,
  чтобы отдать видимый текст и reasoning фрагментами, а не одним ответом.
  Вывод инструментов субагента в события не попадает. События уходят через
  `delegation_events`: исполнитель выставляет приёмник в `ContextVar`, потому
  что граф собирается один раз в реестре и не получает callback на запуск.
  Без приёмника обёртка работает как раньше — `ainvoke` без стрима.
- Перед всплытием `GraphBubbleUp` обёртка обеих форм публикации эмитит
  `delegation.interrupt` с именем субагента. Мост-событие не попадает в
  `app.run_events`: исполнитель запоминает имя и проставляет
  `app.proposals.origin_subagent`, чтобы карточка HITL показала владельца
  вопроса. Вложенная делегация сохраняет самого глубокого субагента.

## Прикладные инструменты (ACI) и HITL

Спеки декларативны, инструменты подключает composition root
(`src/bootstrap/tools/tool_catalog.py` + `tool_bundles.py`): разметка
критичности живёт в `TOOL_CRITICALITY`, side-effect-множество собирается из
неё, а `interrupt_on` специ получает все side-effect инструменты.

| Инструмент | Effect | Критичность | Где истина |
|---|---|---|---|
| `propose_memory` | write (HITL) | `side-effect` | `MemoryService` + подтверждение |
| `propose_procedure` | write (HITL) | `side-effect` | procedural-память + подтверждение |
| `propose_support_issue` | write (HITL) | `side-effect` | черновик обращения + подтверждение |

Внутри `ToolRetryMiddleware` стоит `ToolAttemptMiddleware`: он видит каждую
попытку, которую библиотека иначе скрывает, и передаёт номер через
`ContextVar`. Без привязанного приёмника он прозрачен.

Память (`search_memory`, `propose_memory`, `propose_procedure`), веб-поиск,
поддержка и пользовательские MCP-инструменты подключаются тем же composition
root'ом из `src/bootstrap/tools/{memory,search,support,user_mcp}_tools.py`.
Envelope у всех общий; критичность инструментов чтения — `optional`/`required`,
side-effect — `side-effect`. Наборы задаются `tool_bundles.py` по именам.

Контракт ответа —
`{status, data, error_code, retryable, impact, alternatives, hint, provenance, artifact_ref}`.
`impact`/`alternatives`/`hint` опциональны: `None` — малозначимый инструмент или
отсутствие подсказки, а не ошибка. `status` — `ok | error | unavailable | denied`;
`not_found` даёт `unavailable`, `unauthenticated`/`forbidden` — `denied`.
Разметка критичности (`required | optional | side-effect`) обязательна для
каждого нового инструмента и живёт в `TOOL_CRITICALITY`
(`src/bootstrap/tools/tool_catalog.py`); server-side аргументы предложения
формируются на сервере. Side-effect инструменты объявлены в `interrupt_on`:
LangGraph прерывается до записи, executor создаёт durable
`Proposal`, UI принимает решение, `ResumeRunUseCase` возобновляет граф.
Инструмент сам данные не мутирует. Подробности —
[durable HITL](./src_application_hitl.md).

## Тесты

- `tests/unit/agent_core/` — сборка, порядок middleware,
  fallback, наследование deps/инструментов, бюджеты;
- `tests/unit/agent_core/` — retry-классы, capabilities, декларативные
  саб-агенты;
- `tests/unit/test_registry_and_ui_orchestration.py` — продуктовые спеки;
- `tests/unit/test_degraded_signal.py`, `test_run_executor.py` — деградация и
  goal-predicate.
