# src/bootstrap — composition root

> Единственное место, где собираются адаптеры, use cases и инструменты; исполнитель
> порта (`RegistryRunExecutor`) собирается здесь, реализация — в
> `src/infrastructure/agent_runtime`. Слои `domain`/`application` не импортируют
> `bootstrap`.

```text
src/bootstrap/
├── __init__.py       # публичный API: AppContainer, create/get/reset_app_container, setup/shutdown_observability
├── container.py      # AppContainer: поля, ensure_runtime_ready, процессный синглтон
├── observability.py  # setup/shutdown_observability: neutral config → tracing policy + backend
├── factories/
│   ├── assembly.py   # линейная сборка create_app_container
│   ├── auth.py       # build_auth: throttle, сессии, пароли, CLI-токены
│   ├── engagement.py # build_engagement/build_support: уведомления, цели, агент поддержки
│   ├── agent_stack.py # build_agent_stack: LLM/MCP-сервисы, Secret Vault wiring, middleware deps, регистрация спек
│   ├── internal_mcp.py # build_internal_mcp/register_support_tools: встроенный in-process MCP-шлюз
│   ├── agent_options.py # продуктовый каталог агентов для UI
│   ├── research.py   # build_research_services/build_research_progress: фоновые исследования
│   ├── screening.py  # build_screening: определения задач и wiring middleware
│   ├── decision_models.py # build_decision_models: классификатор, политика, router/auto-mode middleware, build_autonomy_gate
│   ├── speech.py     # create_transcription_service: прикладной фасад локального STT
│   ├── sandbox_workers.py # сборка code_worker/data/doc-analyst и with_sandbox_workers
│   ├── web_access.py # build_public_web и build_web_search_service для web-tools/benchmark
│   ├── storage.py    # StorageBundle и сборка PostgreSQL-хранилищ
│   ├── persistence.py # PostgreSQL-привязка, bootstrap-пользователь, maintenance-хуки
│   ├── runs.py       # RunStackDeps/RunStack и build_run_stack для обоих этапов
│   └── mcp.py        # discovery MCP, декорация спек (HITL, required tools)
├── entrypoints/
│   ├── _common.py    # общие коды выхода (EXIT_UNAVAILABLE=2, EXIT_ALREADY_RUNNING=4), unified-флаг, _lock_dsn
│   ├── worker.py     # durable run-worker (python -m src.bootstrap.entrypoints.worker)
│   ├── memory_worker.py # куратор файловой памяти (python -m src.bootstrap.entrypoints.memory_worker)
│   ├── task_worker.py # unified task-worker: run + куратор памяти (оба lock)
│   ├── runtime_warmup.py # прогрев провайдеров и базовых графов до первого хода
│   ├── disable_user.py # CLI выключения аккаунта с отзывом сессий (требует PostgreSQL)
│   └── create_user.py # CLI provisioning через контейнер (требует PostgreSQL)
├── tools/
│   ├── tool_catalog.py # TOOL_CRITICALITY и side-effect-множество инструментов
│   ├── file_memory_tools.py # search_memory и propose_memory_note (inbox)
│   ├── search_tools.py # веб-поиск за одним инструментом
│   ├── session_search_tool.py # read-only поиск диалогов по названию (session_search)
│   ├── support_tools.py # read-only справка и диагностика запуска для агента поддержки
│   ├── user_mcp_tools.py # инструменты пользовательских MCP: Secret Vault, egress-guard, redaction
│   ├── browser_tools.py # sandbox-only run_playwright для code_worker
│   ├── data_tools.py # sandbox-only inspect_dataset/query_dataset/render_chart/export_table
│   ├── doc_tools.py # sandbox-only extract_document_text/search_document
│   ├── sandbox_runner.py # общий base64-runner и path guard для sandbox-tools
│   ├── web_tools.py # generic web_search/fetch_page для benchmark-сборки
│   ├── tool_bundles.py # именованные наборы инструментов по агентам
│   └── tool_envelope.py # ok/fail envelope для tool call
├── support/
│   └── proposals.py  # SupportProposalGateway: серверный черновик обращения в GitHub
├── agents/
│   ├── product_memory.py # блок PRODUCT.md в system prompt и /product-memory/
│   ├── user_skills.py # список reserved-имён, /skills/user/ и capability user_skills
│   └── user_agents.py # per-user граф с MCP-инструментами, ключом LLM из Vault и LRU-кэшем
└── factories/
    └── … # assembly, mcp, persistence, runs, speech, storage
```

## Порядок сборки

1. Конфиги (`LLMConfig`, `AgentRuntimeConfig`, `PersistenceConfig`, ...).
2. Entrypoints/UI вызывают `await create_bootstrap_container()`: открывают
   PostgreSQL, собирают `StorageBundle` и только затем контейнер.
3. `create_app_container(persistence=handle, storage=bundle)` строит use cases,
   `RunCoordinator`, инструменты и `AppContainer` один раз; оба аргумента
   обязательны. `AppContainer.__post_init__` проверяет обязательные поля и
   называет незаполненное. Доменные блоки собираются фабриками в прежнем
   порядке: `build_auth` → `build_engagement` →
   `build_internal_mcp(tool_map)` → `build_agent_stack` (включая
   `build_screening` и `build_decision_models`) → `build_support` →
   `build_run_stack`; каждая получает явные порты и возвращает собранные
   объекты, инлайн-блоков сборки в контейнере нет. Внутренний MCP-шлюз
   создаётся до `build_agent_stack`, передаётся туда и в `build_support` как
   локальная зависимость: он не поле `AppContainer` и не доступен UI/API как
   прикладная поверхность.
4. `ensure_runtime_ready()` выполняет fail-closed проверку KEK Secret Vault
   (`_validate_secrets_vault`: в `prod` без валидного активного KEK — `FATAL` и
   `SecretsVaultUnavailableError`, entrypoints выходят с `EXIT_UNAVAILABLE`;
   `local`/`test` старт разрешён), MCP-discovery, bootstrap-пользователя,
   reconcile/TTL и health-check провайдера. Пул и адаптеры он не создаёт и не
   переключает. Контейнер отдаёт UI/entrypoints прикладной
   `user_secrets_service` (`UserSecretsService`), а не репозиторий/шифр.
5. Run-стек собирается одной фабрикой `build_run_stack(RunStackDeps)` на
   готовых адаптерах; режим исполнения выводит `resolve_execution_mode`:
   `memory` → `inprocess/test_storage`, PostgreSQL → `worker` или
   `inprocess/mode_inprocess`.
6. Справка собирается в контейнере как `UserDocsService(catalog=FileDocsCatalog())`
   и доступна UI через поле `user_docs_service`; дисковый адаптер живёт в
   `src/infrastructure/support/user_docs.py`, поэтому application не читает
   файлы. Общий кэш подтверждения credential (`ConfirmationCache`, окно
   перепроверки, stale-limit и ограничение размера) находится в
   `src/application/identity/confirmation.py`; cookie-сессия подтверждается
   `confirm_session`/`SessionConfirmation` из `application/identity/auth.py`.
   PostgreSQL-адаптеры identity выполняют scrypt
   (`verify_password`/`burn_password_check`/`hash_password`) через
   `asyncio.to_thread`, не блокируя event loop.
   Каталог подписей `src/application/i18n.py` файлы не читает: его ставит
   `src/infrastructure/config/i18n_files.py` (`load_catalog_files`/
   `install_catalog_files`) из `config/i18n/*.toml`. Установку делают
   UI-адаптер (`ui_reflex/i18n/catalog`), entrypoints `worker`/`memory_worker`/
   `task_worker` и session-fixture `tests/conftest.py`; файловый I/O в
   application запрещён `tests/contract/test_application_no_file_io.py`.
6a. `build_agent_stack` первым строит `ProviderCatalog` из `LLMConfig` и
   `ModelResolver` (app-кредиты — `ConfigAppCredentialResolver`, user — Secret
   Vault) и передаёт их `UserLLMProviderService`, `UserAgentProvider`,
   `ResolveAgentSelectionUseCase` и `build_decision_models(resolver=...)`;
   контейнер отдаёт `provider_catalog`/`model_resolver` как прикладные поля.
   `build_decision_models` загружает `DECISION_MODELS_*`; при `enabled=true`
   создаёт классификатор (`typesafe`/`openai`/`google`) по разрешённому
   endpoint (legacy-поля или `provider+model+driver` из каталога), политику с
   kill switch и бюджетом вызовов, а middleware router/auto-mode передаёт в
   `MiddlewareDependencies.extra_middleware` (маршруты моделей — через
   `ModelResolver`, только read-only allowlist, без HITL и side-effect
   инструментов). Ошибка конфигурации выключает слой с `WARNING` и не
   останавливает старт; политика доступна в контейнере как
   `decision_models_runtime`. `build_autonomy_gate(agent_stack.decision_models)`
   отдаёт `AdaptiveAutonomyGate` только при `enabled` и `autonomy_enabled`;
   контейнер выставляет `get_autonomy_settings_query`, `set_autonomy_mode_use_case`,
   `get_user_spend_summary_query` и `autonomy_hitl_service` (worker получает
   сервис через `RunStackDeps`); ошибка конфигурации оставляет автономию
   выключенной без падения старта. Подробности — [decision_models](./decision_models.md).
7. При `FILE_MEMORY_ENABLED=true` composition root собирает
   `memory_workspace_service`, `memory_inbox_service`, `user_skills_service`
   (`bootstrap/agents/user_skills.py`) и `memory_ui_service`; при
   `curator_active=true` — ещё `MemoryCurationService` с адаптерами
   `RegistryMemoryCuratorAgent` и `AgentCoreProductMemorySource`
   (`src/infrastructure/agent_runtime/memory_curator.py`). Для per-user графов
   собирается composite backend с `/memory/`, `/input/` и `/skills/user/`
   (последний — только `assistant` и его саб-агентам), а продуктовая память
   даёт блок `<product_memory>` и `/product-memory/`. В контейнере выставлены
   прикладные поля `memory_ui_service`, `request_memory_curation_use_case`,
   `get_memory_curation_status_query` и `memory_curation_service`; worker'ы
   поднимают curation-loop внутри memory-lock. При `FILE_MEMORY_ENABLED=false`
   сервисы `None`, маршруты `/memory/`/`/input/`/`/skills/user/` не монтируются,
   память выключена честно, use case отвечает `disabled`, а инструменты памяти —
   `degraded`/`disabled`.

Тестовый контейнер собирается `tests.support.container.build_test_container`:
он передаёт memory-handle и `StorageBundle` из `tests.support.storage`.
`tests.support` не импортируется из `src`, integration, scripts или devtools.
Тип поля контейнера — порт хранилища; конкретная реализация выбирается при
сборке, поэтому `bind_run_storage`/`.use(...)` в runtime отсутствуют.

Канон новой backend-фичи: отдельный `factories/<имя>.py` с `build_<имя>(...)`
(явные входы и выходы, без глобалей), поле контейнера и одна строка вызова в
`create_app_container`. Образец — screening: его фабрика занесла в
`assembly.py` только импорт, гейт и wiring. Инлайн-блоки в
`create_app_container` — переводимый в фабрики долг, не образец для
копирования. Новое поле `MiddlewareDependencies` коммитится отдельно от
логики фичи: слот и его использование — разные крупные шаги (§7 корневого
AGENTS.md).

## Наблюдаемость и feedback

Entrypoints (`worker`, `task_worker`, `memory_worker`) и UI поднимают и гасят
наблюдаемость через `src.bootstrap.observability`: `setup_observability()`
загружает нейтральный `ObservabilityConfig` (или переводит legacy `PHOENIX_*` в
Phoenix-секцию, если `OBSERVABILITY_*` не задан), проверяет инварианты и
передаёт `TracingPolicy` с выбранным backend-адаптером в ядро трейсинга;
`shutdown_observability()` закрывает handle и backend. `src.bootstrap`
сохраняет совместимые имена `setup_tracing`/`shutdown_tracing`, которые идут
через тот же neutral selector. Ошибка конфигурации не включает Phoenix молча;
`required=false` деградирует выключенным handle, `required=true` поднимает
типизированную ошибку. `build_agent` слой не запускает.

`assembly.py` не читает `PhoenixTracingConfig` напрямую: он вызывает
`resolve_observability_config()` и generic-билдер
`build_feedback_annotation_binding(config, runs=run_stack.run_repository)`,
который выбирает annotator по capabilities backend'а (Phoenix — существующий
`PhoenixFeedbackAnnotator`, Langfuse — `LangfuseFeedbackSink`, MLflow/Opik —
`(None, None)`) и отдаёт `RepositoryRunTraceLookup`. Детали —
[src_infrastructure_observability](./src_infrastructure_observability.md).

## Provisioning пользователя

Bootstrap-пользователь из `SISYPHUS_BOOTSTRAP_*` (`RuntimeEnvConfig`, дефолты
`usr_admin`/`admin`, пароль расшифровывается из `enc:`) создаётся при первом
`ensure_runtime_ready` (login или `/readyz`). В `APP_ENV=prod` роль `admin`
запрещена без `SISYPHUS_BOOTSTRAP_ALLOW_ADMIN=1`, а `scripts/ops/production_preflight.py`
требует, чтобы логин и пароль bootstrap не были заданы в env:
production-пользователя создаёт CLI. Создание и наличие bootstrap-пользователя
логируются `INFO` с `user_id`/`role`, пароль в лог не попадает.

`entrypoints/create_user.py` вызывает `create_bootstrap_container()`, а затем
`AppContainer.provision_user`; `factories.persistence.provision_user` берёт
`PostgresUserRepository` из пула контейнера. CLI завершается отказом, если
handle не PostgreSQL: in-memory пользователь не переживает процесс. Повтор с
тем же логином возвращает существующую запись, поэтому команда идемпотентна.

## Границы

- `AppContainer` — единственный владелец жизненного цикла пула и адаптеров.
- UI получает use cases, запросы и узкие сервисы, а не репозитории: диагностику
  отдаёт `GetRuntimeStatusQuery`, изменение MCP-каталога —
  `UserMCPChangeService`, справку — `user_docs_service` (`UserDocsService`).
  Контрактный тест запрещает UI читать
  `proposals`/`persistence_handle`/`user_agent_provider` и другие поля
  адаптеров; проверка идёт по аннотациям полей `AppContainer`, а не только по
  суффиксу имени: поле, доступное UI, обязано иметь тип из `src.application`
  (никаких `Any`, `src.infrastructure` или доменных портов).
- Поля контейнера типизированы контрактами, а не адаптерами: `user_repo` —
  составной `IdentityUserRepositoryPort` (доменный `UserRepositoryPort` +
  прикладные возможности входа/профиля/регистрации), `auth_service` —
  `SessionAuthPort`, `memory_store` — `DeclarativeMemoryStorePort`,
  `user_secrets_service` — `UserSecretsService`, `user_agent_provider` —
  `AgentRuntimeCachePort`; конкретные адаптеры выбирает
  `create_app_container`. `user_secrets_service` собирается из
  `PostgresUserSecretRepository` и `EnvelopeSecretCipher` (KEK из env);
  `middleware_deps` получает redactor из `infrastructure.security.secret_redaction`,
  а `user_mcp_tools`/`user_agents` разрешают секреты только через Vault.
- `transcription_service` — прикладной `SpeechTranscriptionService` с
  `max_audio_bytes` и `transcribe`; `factories/speech.py` оборачивает
  `WhisperTranscriber` и его `SpeechConfig`, поэтому UI `/api/transcribe` не
  читает конфигурацию инфраструктурного адаптера.
- Один run-worker по умолчанию (multi — по флагу) и отдельный memory-worker
  (куратор файловой памяти, opt-in) — [worker_instances](./worker_instances.md);
  unified `task-worker` совмещает run и curation-loop под memory-lock.
- Инструменты подключаются здесь, спеки остаются декларативными.
- При активном sandbox `build_agent_stack` через `sandbox_workers.py`
  собирает `AsyncSubAgentSpec`-воркеров (`subagent.code_worker`,
  `subagent.data_analyst`, `subagent.doc_analyst`) с привязкой к sandbox
  backend, регистрирует их скрытыми системными спеками
  (`allowed_roles=('system',)`, `metadata={'system_only': True}`) и монтирует в
  `AgentCapabilities.async_subagents` продуктового ассистента; data/doc-пакеты
  попадают только в `tools` своих аналитиков, а не в основной bundle.
  `code_worker`/`data_analyst`/`doc_analyst` сохраняют пользовательские скиллы,
  prompt caching и лимиты 30/25, а `with_sandbox_workspace`/`user_skills`/
  `prompt_caching` обходят `async_subagents` и `pre_action_reviewers`. При
  выключенном sandbox async-воркеры не собираются и не регистрируются;
  синхронный слой `SubAgentSpec` удалён. `speculative_fork_assistant`,
  research/support/curators остаются без `async_subagents`; клон fork-спеки
  явно очищает их. `integration_worker` с benchmark-only CLI-шимами `gws`/`gh`
  добавляется только wrapper-ом (`include_integration=True`) и исполняется
  локальным адаптером фоновых задач. `web_access.py` собирает общий поисковый
  сервис и SSRF-safe чтение страниц; его переиспользуют composition root и
  benchmark-wrapper для generic `web_search`/`fetch_page`.
- `SubagentTaskWiring` (`factories/subagent_tasks.py`) собирается после
  `build_run_stack`: `RunStackDeps.parent_deliveries` получает реальный
  `CheckpointParentDeliveryAdapter(checkpointer, conversations)`,
  `MiddlewareDependencies.subagent_tasks` — `wiring.port`; привязка middleware
  к реестру откладывается (`build_agent_stack(bind_middleware_deps=False)`) до
  сборки run-стека и wiring. Собранный wiring доступен в
  `AppContainer.subagent_task_wiring`.
- Read-only агент поддержки регистрируется условно: после сборки
  `RunRepositoryPort`/`RunEventStorePort` и только при
  `FeatureConfig.support_assistant is FeatureState.ON`. Инструменты
  поддержки собираются после run-портов, а не через доменный `tool_map`, и
  добавляются в общий внутренний MCP-шлюз отдельным scope строго из
  `search_product_docs`/`get_run_diagnostics` (+ `propose_support_issue` при
  настроенном публикаторе); его обёртки — единственное, что видит спека.
  При `off`/`soon` агента нет в реестре и пункт «Помощь» в UI скрыт или неактивен.
  Если настроен `SupportConfig.github` и есть PAT, в спеку добавляется
  `propose_support_issue` с `interrupt_on`; без токена агент остаётся read-only.
  `build_support` возвращает `SupportRuntime(gateway, publisher)`, а
  `AppContainer.aclose()` закрывает общий `httpx.AsyncClient` publisher'а.
- Внутренний in-process MCP-шлюз (`factories/internal_mcp.py`) регистрирует
  все доменные tools `tool_map`, задаёт scope `assistant` (полный bundle) и
  `research_assistant` (read-only bundle), а позже — отдельный scope
  `support_assistant`. `build_agent_stack` монтирует обёртки в спеки (общему
  агенту — с `defer_loading`) и не даёт внешнему MCP вырезать их:
  `register_mcp_tools` заменяет только внешние admin-MCP инструменты и
  добавляет их общему агенту. `session_search` — read-only инструмент поиска
  диалогов по названию: собирается в `assembly.py` поверх
  `SessionSearchService` (`ConversationReadModelPort`), входит в `assistant` и
  `research_assistant`, но не в `support_assistant`; `user_id` берётся из
  `RunnableConfig.configurable`, а не из аргументов.
- Каталог UI `product_agent_options` содержит `assistant` и добавляет
  `support_assistant`, только если тот зарегистрирован (флаг фичи включён);
  переключатель агентов в welcome скрывается при одном варианте.
- Внутренние id воркеров `subagent.*` отклоняются
  `ResolveAgentSelectionUseCase` из всех источников выбора (`ForbiddenError`),
  даже для роли `system`; серверный приём фоновой задачи выбирает воркера
  отдельным путём.
- Инструменты регистрируются в `tool_map` до `select_bundle`: bundle выбирает
  их по имени, поэтому пропущенная регистрация валит сборку контейнера, а не
  рантайм. Side-effect инструменты подключаются через `interrupt_on` и
  применяются только после подтверждения, под журналом `proposal:<id>`.
- `tools/`, `agents/` не импортируют `container`: зависимости приходят
  аргументами. `entrypoints/` берут контейнер через публичный API пакета.
- `RegistryRunExecutor` не хранит состояние UI и не формирует `seq` — это
  делает use case.

## Тесты

`tests/unit/agent_core/`,
`tests/contract/test_clean_architecture_contracts.py`,
`tests/unit/bootstrap/test_observability_lifecycle.py`,
`tests/unit/bootstrap/test_feedback_annotations_wiring.py`,
`tests/unit/test_worker_entrypoint.py`,
`tests/unit/test_memory_curation_worker_entrypoints.py`,
`tests/unit/bootstrap/test_file_memory_wiring.py`,
`tests/unit/bootstrap/test_user_skills_wiring.py`,
`tests/unit/bootstrap/test_session_search_tool.py`,
`tests/unit/bootstrap/test_session_search_wiring.py`,
`tests/unit/bootstrap/test_secrets_vault_wiring.py`,
`tests/unit/test_task_worker_entrypoint.py`,
`tests/unit/test_create_user_entrypoint.py`.
