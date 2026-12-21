# src/agent_core/registry — реестр агентов

`AgentRegistry` — единственный источник истины для сборки и выбора агентов:
он регистрирует `AgentSpec`, проверяет дерево саб-агентов, применяет ролевой
ACL и кэширует скомпилированные `AgentHandle` **на уровне процесса**, а не в
состоянии UI-сессии (графы `create_deep_agent` не сериализуются в JSON).

```text
registry/
├── registry.py   # AgentRegistry, UnknownAgentError, AgentAccessDeniedError
├── specs.py      # ASSISTANT_SPEC, SUPPORT_ASSISTANT_SPEC, RESEARCH_ASSISTANT_SPEC,
│                 # DEFAULT_PRODUCT_SPECS, RESEARCH_SYSTEM_SPECS
└── workers.py    # CODE_WORKER_SUBAGENT, DATA_ANALYST_SUBAGENT,
                  # DOC_ANALYST_SUBAGENT, INTEGRATION_WORKER_SUBAGENT (sandbox-only)
```

## API

| Метод | Назначение |
|---|---|
| `register(spec, is_default=False, max_subagent_depth=None)` | Регистрация или замена спеки; handle этого агента сбрасывается |
| `names()` / `list_specs()` / `get_spec(name)` | Чтение зарегистрированных спек |
| `allowed_specs(user_role=None)` / `check_access(name, *, user_role=None)` | ACL по `allowed_roles`; роль — keyword-only, чтобы `check_access(None)` не читался как «доступ без роли» |
| `get_handle(name, ...)` | Ленивая сборка и кэш `AgentHandle` |
| `warmup(...)` | Прогрев графов (кэш моделей не потокобезопасен по записи) |
| `bind_persistence(*, checkpointer=None, store=None)` | Привязка общего слоя исполнения |
| `binding_generation` | Поколение привязки; входит в ключ производных per-user кэшей графов |
| `clear_cache()` / `reset()` | Сброс кэша графов и сдвиг поколения привязки / полная очистка |

## Инварианты

- При регистрации проверяются уникальность `name`, глубина и уникальность
  `delegation_tool_name` в дереве `subagents`; при `max_subagent_depth=0`
  делегирование отключено.
- `bind_persistence` — единственный способ сообщить реестру checkpointer/store;
  значения подставляются в `build_agent()`, если вызывающий код не передал свои.
- Повторная привязка **сбрасывает кэш**: скомпилированный граф навсегда
  захватывает свой checkpointer, поэтому после fallback
  `AsyncPostgresSaver → InMemorySaver()` кэш обязан быть пустым.
- Composition root вызывает привязку дважды: при сборке контейнера
  (`create_in_memory_persistence`) и после `ensure_runtime_ready()`
  (`init_persistence_with_fallback`).
- `clear_cache()` сдвигает `binding_generation` (без повторной очистки handle'ов):
  производные кэши ключуются поколением, поэтому per-user графы пересобираются
  после `HarnessConfig.reload()` и перерегистрации профилей/`excluded_tools`.
  Handle, собранный параллельно со сдвигом поколения, в кэш не попадает.
- Реестр сознательно остаётся одним классом и одним файлом (решение владельца
  2026-12-14): правки редкие и атомарные, а распил на facade/cache/ACL создал
  бы три единицы стыков вместо одной. Пересечения параллельных workstream'ов
  снимаются динамическим владением, а не дроблением.

## Sandbox-воркеры

`workers.py` объявляет декларативные `CODE_WORKER_SUBAGENT` (`code_worker`:
`filesystem_mode='all'`, `allow_shell_execute=True`, tool `run_playwright`),
`DATA_ANALYST_SUBAGENT` (`data_analyst`), `DOC_ANALYST_SUBAGENT` (`doc_analyst`) и
`INTEGRATION_WORKER_SUBAGENT` (`integration_worker`: shell для benchmark-only
CLI `gws`/`gh`): аналитики имеют `filesystem_mode='all'`,
`allow_shell_execute=False`. Они не входят в `DEFAULT_PRODUCT_SPECS` и не несут
инструментов в декларации: `DATA_ANALYST_SUBAGENT.tools` и
`DOC_ANALYST_SUBAGENT.tools` пусты, а data/doc-tools и `integration_worker`
подключает composition root/benchmark-wrapper только при активном sandbox (и
только своим аналитикам; `integration_worker` — лишь по флагу wrapper-а).
Промпты загружаются из `prompts/system/subagents/workers/`.

## Продуктовые спеки

- `assistant` — продуктовый агент базы: планирует работу, читает память и
  веб-поиск, готовит материалы и подтверждаемые действия; side-effect
  инструменты попадают в `interrupt_on` composition root'ом (см.
  [src_agent_core_agents](./src_agent_core_agents.md)).
- `support_assistant` — агент помощи: читает пользовательскую справку и
  метаданные последнего запуска, готовит черновик обращения в поддержку
  (`propose_support_issue`); включается флагом `FeatureConfig.support_assistant`
  и не входит в `DEFAULT_PRODUCT_SPECS`.
- `research_assistant` — системная спека фоновых исследований
  (`allowed_roles=('system',)`); в `DEFAULT_PRODUCT_SPECS` не входит и
  регистрируется из `RESEARCH_SYSTEM_SPECS`.

Промпт агента упоминает только инструменты, которые есть в его `BUNDLES`:
модель не должна обещать действие, недоступное в текущем наборе.

Метаданные `ui_label` / `ui_starter_label` / `ui_starter_message` живут в
`AgentSpec.metadata` и попадают в метаданные спанов сборки
(`system_prompt_chars` и соседи); рантаймная UI-проекция их не читает —
стартеры экрана приветствия задаются i18n-ключами `chat.welcome.starter_*`,
а `AgentSpecView` наружу отдаёт только `name`/`provider`.

## Тесты

`tests/unit/test_registry_and_ui_orchestration.py`,
`tests/unit/test_checkpointer_fallback.py`,
`tests/unit/agent_core/test_registry_binding.py`,
`tests/unit/test_user_agents.py`,
`tests/unit/agent_core/`.
