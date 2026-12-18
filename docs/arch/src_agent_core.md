# src/agent_core — композиция ядра

Ядро агентов собрано из независимых пакетов, и импортный граф между ними
направлен в одну сторону. Фактическое направление: `harness` → `models`;
`agents` → (`harness`, `models`, `prompts`, `agent_tracing`);
`registry` → (`agents`, `harness`, `prompts`, `skills`). `mcp`,
`persistence` и `skills` не зависят от остальных подпакетов ядра, а модуль
`state_projection` не импортирует их вовсе.

На уровне модуля обратных ссылок нет. `prompts` импортирует
`agents.settings` только внутри функции, а `registry/specs` — пакет
`prompts` после его базовых импортов: это разрывы циклов, а не направление
зависимости. Граф фиксирует contract-тест
`tests/contract/test_clean_architecture_contracts.py`.

В целевой **Clean Architecture** (`AGENTS.md`) `src/agent_core/` — адаптер и
оркестратор агентного рантайма: он не протекает в `src/domain/` и не смешивается
с UI-адаптером `src/ui_reflex/`.

```text
src/
├── domain/              # сущности (User, Goal), порты (Protocol)
├── application/         # DTO, порты, use cases, события и ошибки
├── bootstrap/           # composition root: AppContainer, entrypoints, tools, agents
├── agent_core/          # агентный движок на deepagents
│   ├── models/          # ProviderProfile (LLMConfig) -> BaseChatModel, health-check
│   ├── harness/         # HarnessProfile под семейство LLM + ThinkMiddleware
│   ├── agent_tracing/   # OpenTelemetry/OpenInference -> Arize Phoenix
│   ├── prompts/         # PromptRegistry и изоляция недоверенного ввода
│   ├── agents/          # AgentSpec + middlewares + builders + factory -> AgentHandle
│   ├── mcp/             # клиент, default-deny политика, сборка tools
│   ├── registry/        # AgentRegistry: кэш AgentHandle, ACL, warmup, persistence
│   ├── skills/          # библиотека продуктовых скиллов и backend `/skills/`
│   ├── persistence/     # AsyncPostgresSaver / AsyncPostgresStore + fallback
│   └── state_projection.py # проекция состояния графа в события/UI
├── infrastructure/      # config, logging, masking, http, persistence и адаптеры портов
└── ui_reflex/           # presentation layer — Reflex
```

## Принципы

- **Async-only на границах.** Синхронны только чистые сборщики объектов
  (конструктор модели, компиляция графа) — они не делают сетевого I/O.
  Health-check провайдера, проверка коллектора и запуск агента асинхронны.
- **Конфиг снаружи, объекты внутри.** У каждого слоя свой `*Config` на базе
  `BaseAppConfig` (`LLM_`, `HARNESS_`, `PHOENIX_`, `AGENT_`, `HTTP_`, `LOG_`,
  `MASK_`, `PERSISTENCE_`) и файл `config/*.toml`. Прикладной код не читает
  окружение напрямую.
- **Три уровня конфигурации агента** (`AGENTS.md` §2): `AgentSpec` (продуктовый
  режим), `ProviderProfile` (подключение LLM), `HarnessProfile` (поведение
  рантайма под семейство модели). Секции провайдеров описаны только в
  `config/harness.toml`; Python-дефолтов, дублирующих TOML, нет.
- **Ленивые импорты интеграций.** `langchain_openai`, `langchain_deepseek`,
  `phoenix.otel` импортируются внутри функций: отсутствие пакета превращается
  в доменную ошибку слоя, а не в `ImportError` при старте.
- **Fail-open для наблюдаемости, fail-fast для контракта.** Нет коллектора при
  `required=False` — работаем без спанов. Нет ключа провайдера в prod или
  неизвестный профиль — падаем сразу.
- **Точки расширения вместо форков:** `register_builder` (модели),
  `extra_middleware` (агенты), `subagents` (делегирование через `task_<name>`).

## Границы ответственности

| Слой | Знает про | Не знает про |
|---|---|---|
| `models` | профили провайдеров (`LLMConfig`), SDK чат-моделей | агентов, трейсинг, UI |
| `harness` | `HarnessConfig`, `deepagents.HarnessProfile`, `ThinkMiddleware`, схемы и ` thinking` | прикладные сценарии, UI |
| `agent_tracing` | OTel, OpenInference, Phoenix (`PhoenixTracingConfig`) | агентов, домен, UI |
| `prompts` | `PromptRegistry`, изоляция `user_request`/`untrusted_data` | LLM-провайдеров, UI |
| `agents` | `create_deep_agent`, middleware, `AgentSpec`, `AgentRuntimeConfig` | `ChatOllama`/`ChatMistralAI` напрямую, состояние UI |
| `registry` | `AgentRegistry`, `warmup()`, ACL, `bind_persistence` | детали HTTP/SDK и состояние UI |
| `persistence` | `PersistenceConfig`, checkpointer/store, fallback | прикладные таблицы `app.*` |

## Путь одного запуска

```text
UI → AcceptTurnUseCase → RunCoordinator (durable app.runs)
   → worker/executor → AgentRegistry.get_handle → AgentHandle.astream
   → EventEnvelope (seq) → app.run_events → UI polling
```

Прикладной контракт событий, ошибок и статусов — [src_application](./src_application.md);
run core и worker — [src_application_runs](./src_application_runs.md);
executor — [src_infrastructure_agent_runtime](./src_infrastructure_agent_runtime.md).
