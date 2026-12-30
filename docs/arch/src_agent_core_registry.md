# src/agent_core/registry — реестр агентов

`AgentRegistry` — единственный источник истины для сборки и выбора агентов:
он регистрирует `AgentSpec`, применяет ролевой ACL и кэширует скомпилированные
`AgentHandle` **на уровне процесса**, а не в состоянии UI-сессии (графы
`create_deep_agent` не сериализуются в JSON).

```text
registry/
├── registry.py   # AgentRegistry, UnknownAgentError, AgentAccessDeniedError
├── specs.py      # ASSISTANT_SPEC (default), SUPPORT/RESEARCH/MEMORY_CURATOR specs
└── workers.py    # CODE_WORKER_SUBAGENT, DATA_ANALYST_SUBAGENT, DOC_ANALYST_SUBAGENT,
                  # INTEGRATION_WORKER_SUBAGENT (sandbox-only, AsyncSubAgentSpec)
```

## API

| Метод | Назначение |
|---|---|
| `register(spec, is_default=False)` | Регистрация или замена спеки; handle этого агента сбрасывается, при изменении существующей спеки сдвигается поколение привязки; повторная регистрация идентичной спеки — no-op |
| `names()` / `list_specs()` / `get_spec(name)` | Чтение зарегистрированных спек |
| `allowed_specs(user_role=None)` / `check_access(name, *, user_role=None)` | ACL по `allowed_roles`; роль — keyword-only, чтобы `check_access(None)` не читался как «доступ без роли» |
| `get_handle(name, ...)` | Ленивая сборка и кэш `AgentHandle` |
| `get_ephemeral_handle(name, ...)` | Сборка эфемерного графа (`metadata.ephemeral=True`) без checkpointer/store/deps и без записи в кэш |
| `warmup(...)` | Прогрев графов (кэш моделей не потокобезопасен по записи); эфемерные спеки не прогреваются |
| `warmup_names()` | Имена спек, которые собираются общим checkpointer'ом (без эфемерных) |
| `bind_persistence(*, checkpointer=None, store=None)` | Привязка общего слоя исполнения |
| `binding_generation` | Поколение привязки; входит в ключ производных per-user кэшей графов |
| `clear_cache()` / `reset()` | Сброс кэша графов и сдвиг поколения привязки / полная очистка |

## Инварианты

- При регистрации проверяются уникальность `name` и кэш handle'ов; дерева
  синхронных `subagents` и лимита глубины больше нет. Идентичная повторная
  регистрация не сбрасывает handle и не сдвигает `binding_generation`;
  изменённая спека сбрасывает handle агента и сдвигает поколение, поэтому
  производный per-user кэш `UserAgentProvider` пересобирает граф с новыми
  tools/interrupt_on.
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

`workers.py` объявляет `AsyncSubAgentSpec` с внутренними id `subagent.<name>`:
`CODE_WORKER_SUBAGENT` (`subagent.code_worker`: `workspace_access='exclusive'`,
`update_strategy='enqueue'`, `deadline_sec=1800`, `filesystem_mode='all'`,
`allow_shell_execute=True`), `DATA_ANALYST_SUBAGENT` (`subagent.data_analyst`:
`artifacts`/`interrupt`/900, shell выключен), `DOC_ANALYST_SUBAGENT`
(`subagent.doc_analyst`: `artifacts`/`interrupt`/900) и
`INTEGRATION_WORKER_SUBAGENT` (`subagent.integration_worker`:
`exclusive`/`enqueue`/1800, shell для benchmark-only CLI `gws`/`gh`). Все
воркеры имеют лимиты 30/25, `allow_user_mcp=False`, пустой `interrupt_on`,
`allowed_roles=('system',)` и `metadata={'system_only': True}`; короткое
`agent_type` снимает префикс `subagent.`. Промпты загружаются из
`prompts/system/subagents/workers/`.

Декларации не несут инструментов: data/doc/browser tools и `integration_worker`
подключает composition root/benchmark-wrapper только при активном sandbox (и
только своим воркерам; `integration_worker` — лишь по флагу wrapper-а).
Composition root регистрирует воркеров скрытыми корневыми спеками, а
`AsyncSubAgentSpec.sandbox_side_effect_tools` фиксирует sandbox-only
side-effect инструменты (`execute`, `render_chart`, `export_table`), не
ослабляя классификацию `capabilities.side_effect_tools`.
`ResolveAgentSelectionUseCase` отклоняет id `subagent.*` из
command/modes/session/profile; серверный приём фоновой задачи выбирает воркера
отдельным путём (`subagent_run_agent_id`).

## Продуктовые спеки

- `assistant` — единственный продуктовый выбор и дефолт: `todo_list=True`,
  `think=True`, `filesystem_mode='read_only'`, каталоги скиллов библиотеки,
  `interrupt_on` для write/destructive внешних MCP-инструментов (добавляет
  composition root), явный `required_tools=()`. Инструменты приходят только
  через внутренний in-process MCP-шлюз и помечены `defer_loading` в
  представлении агента.
- `support_assistant`, `research_assistant`, `memory_curator` и
  `skill_curator` — отдельные узкие агенты без объединения с общим: support
  видит только справку/диагностику и остаётся `allow_user_mcp=False`,
  `filesystem_mode='none'`; research — read-only.
- `memory_curator` — скрытый системный эфемерный агент куратора файловой
  памяти: `allowed_roles=('system',)`, `metadata={'system_only': True,
  'ephemeral': True}`, без
  tools/ФС/skills/memory/async_subagents/pre_action_review, `response_format`
  — `CuratorDecision`. В `DEFAULT_PRODUCT_SPECS` и UI-каталог не входит; ACL
  обычного пользователя его отклоняет; `get_handle`/`warmup` для эфемерной
  спеки отказывают, сборка идёт только через `get_ephemeral_handle` без общего
  checkpointer.
- `skill_curator` — скрытый системный эфемерный агент куратора пользовательских
  скиллов: те же ограничения, `response_format` — `SkillCuratorDecision`
  (`extra='forbid'`, только поля `UserSkillFields`), без
  tools/ФС/skills/memory/async_subagents/pre_action_review;
  `warmup`/`get_handle` отказывают, вызов только через
  `get_ephemeral_handle`.
- `speculative_fork_assistant` — скрытая read-only спека спекулятивных веток:
  `SPECULATIVE_FORK_ASSISTANT_ID` в `specs.py`, регистрируется composition
  root'ом клонированием смонтированного `assistant` с фильтрацией
  side-effect/HITL/execute/MCP инструментов, `allow_user_mcp=False`,
  `filesystem_mode='read_only'`, `skills=()`, `user_skills=False`,
  `async_subagents=()`, `pre_action_review=None`, `pre_action_reviewers=()`,
  `tool_call_limit=10`, `model_call_limit=8`, `allowed_roles=('system',)`,
  `metadata={'system_only': True}`. В `DEFAULT_PRODUCT_SPECS` и каталог UI не
  входит.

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
