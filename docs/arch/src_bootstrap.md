# src/bootstrap — composition root

> Единственное место, где собираются адаптеры, use cases и инструменты; исполнитель
> порта (`RegistryRunExecutor`) собирается здесь, реализация — в
> `src/infrastructure/agent_runtime`. Слои `domain`/`application` не импортируют
> `bootstrap`.

```text
src/bootstrap/
├── __init__.py       # публичный API: AppContainer, create/get/reset_app_container
├── container.py      # AppContainer: поля, ensure_runtime_ready, процессный синглтон
├── factories/
│   ├── assembly.py   # линейная сборка create_app_container + публичный веб/memory-extractor
│   ├── persistence.py # PostgreSQL-привязка, bootstrap-пользователь, maintenance-хуки
│   ├── runs.py       # RunStackDeps/RunStack и build_run_stack для обоих этапов
│   └── mcp.py        # discovery MCP, декорация спек (HITL, required tools)
├── entrypoints/
│   ├── worker.py     # durable run-worker (python -m src.bootstrap.entrypoints.worker)
│   ├── memory_worker.py # extraction worker (python -m src.bootstrap.entrypoints.memory_worker)
│   └── create_user.py # CLI provisioning через контейнер (требует PostgreSQL)
├── tools/
│   ├── tool_catalog.py # TOOL_CRITICALITY и side-effect-множество инструментов
│   ├── memory_tools.py # search_memory/propose_memory/propose_procedure
│   ├── search_tools.py # веб-поиск за одним инструментом
│   ├── support_tools.py # справка и черновик обращения в поддержку
│   ├── user_mcp_tools.py # инструменты пользовательских MCP-серверов
│   ├── tool_bundles.py # именованные наборы инструментов по агентам
│   └── tool_envelope.py # ok/fail envelope для tool call
├── agents/
│   └── user_agents.py # per-user граф с MCP-инструментами и LRU-кэшем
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
   называет незаполненное, а включённое LLM-извлечение памяти с несобираемой
   моделью валит старт вместо тихого baseline.
4. `ensure_runtime_ready()` выполняет MCP-discovery, bootstrap-пользователя,
   reconcile/TTL и health-check провайдера. Пул и адаптеры он не создаёт и не
   переключает.
5. Run-стек собирается одной фабрикой `build_run_stack(RunStackDeps)` на
   готовых адаптерах; режим исполнения выводит `resolve_execution_mode`:
   `memory` → `inprocess/test_storage`, PostgreSQL → `worker` или
   `inprocess/mode_inprocess`.

Тестовый контейнер собирается `tests.support.container.build_test_container`:
он передаёт memory-handle и `StorageBundle` из `tests.support.storage`.
`tests.support` не импортируется из `src`, integration, scripts или devtools.
Тип поля контейнера — порт хранилища; конкретная реализация выбирается при
сборке, поэтому `bind_run_storage`/`.use(...)` в runtime отсутствуют.

## Provisioning пользователя

Bootstrap-пользователь из `SISYPHUS_BOOTSTRAP_*` создаётся при первом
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
  `UserMCPChangeService`. Контрактный тест запрещает UI читать
    поля репозиториев и адаптеров (`proposals`/`persistence_handle`/
  `user_agent_provider` и другие).
- Один run-worker по умолчанию (multi — по флагу) и отдельный memory-worker —
  [worker_instances](./worker_instances.md).
- Инструменты подключаются здесь, спеки остаются декларативными.
- Read-only агент поддержки регистрируется условно: после сборки
  `RunRepositoryPort`/`RunEventStorePort` и только при
  `FeatureConfig.support_assistant is FeatureState.ON`. Инструменты
  поддержки собираются после run-портов, а не через продуктовый `tool_map`; при
  `off`/`soon` агента нет в реестре и пункт «Помощь» в UI скрыт или неактивен.
  Если настроен `SupportConfig.github` и есть PAT, в спеку добавляется
  `propose_support_issue` с `interrupt_on`; без токена агент остаётся read-only.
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
`tests/unit/test_variant_tools.py`,
`tests/contract/test_clean_architecture_contracts.py`,
`tests/unit/test_worker_entrypoint.py`,
`tests/unit/test_memory_worker_entrypoint.py`,
`tests/unit/test_create_user_entrypoint.py`.
