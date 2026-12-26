# src/agent_core/prompts — промпты и изоляция недоверенного ввода

Пакет закрывает две задачи: версионирование системных промптов продуктовых
агентов из md-шаблонов и структурную границу между инструкциями человека и
недоверенными данными (загруженные документы, веб-страницы, результаты
инструментов).

```text
prompts/
├── loader.py      # SystemPromptTemplate, load_system_prompt,
│                  # parse_system_template, read_system_template
├── registry.py    # PromptTemplateSpec, PromptRegistry,
│                  # isolate_untrusted_block, isolate_user_request,
│                  # compose_runtime_user_prompt, prompt_trace_context,
│                  # load_configured_subagent_prompts, default_prompt_registry
└── system/        # md-шаблоны системных промптов (источник текста)
    ├── assistant.md
    ├── support_assistant.md
    ├── research_assistant.md
    ├── memory_curator.md
    ├── skill_curator.md
    └── subagents/workers/{code_worker,data_analyst,doc_analyst,integration_worker}.md
```

## Md-шаблоны системных промптов

Текст системного промпта продуктового агента живёт в
`system/<stem>.md` (субагент — `system/subagents/<parent>/<stem>.md`) и
загружается при импорте `registry/specs.py` (продуктовые агенты) и
`registry/workers.py` (sandbox-воркеры): `AgentSpec.system_prompt` и
`SubAgentSpec.system_prompt` — результат `load_system_prompt(...)`.

Контракт шаблона (fail-closed на сборке, как опечатка ключа в
`[subagent_prompts]`):

- frontmatter обязателен: `name` (== stem файла), `version`, `description`;
- тело непустое и возвращается как есть: системный промпт не рендерится через
  `str.format`, фигурные скобки в тексте не интерпретируются;
- CRLF нормализуется в LF;
- отсутствие файла, чужое `name` или битый frontmatter — исключение при
  импорте, а не пустой промпт в рантайме.

Инлайн-промпты в коде спек больше не хранятся: правка текста — это правка
md-файла с поднятием `version` в frontmatter.

## PromptRegistry

`PromptTemplateSpec` хранит имя, версию и шаблон; `render(**variables)`
подставляет значения (для системных промптов не используется — они не
содержат плейсхолдеров). `PromptRegistry` регистрирует и выдаёт шаблон по
имени и опциональной версии. `default_prompt_registry()` регистрирует
продуктовые агенты под именами `platform.<stem>` (`assistant`,
`support_assistant`, `research_assistant`, `memory_curator`,
`skill_curator`): тело и версия
берутся из `system/<stem>.md`, собственной копии текста реестр не хранит.

## Промпты субагентов

Дефолт субагента — `SubAgentSpec.system_prompt`, загруженный из
`system/subagents/<parent>/<stem>.md` спекой. Sandbox-воркеры
(`registry/workers.py`) держат шаблоны в `system/subagents/workers/<stem>.md`.
Переопределение задаётся в `[subagent_prompts]` (`config/agents.toml`) по ключу
`<agent>/<subagent>` и регистрируется в тот же `PromptRegistry`
(`register_subagent_prompt` / `subagent_prompt_spec` /
`replace_subagent_prompts`). `load_configured_subagent_prompts` атомарно
заменяет снимок override'ов (сначала валидирует все записи): ключ, удалённый
из конфигурации при reload, исчезает, а ошибка не оставляет реестр
полусобранным. `register_default_specs` загружает конфигурацию и отвергает
неизвестный ключ (`DEFAULT_PRODUCT_SPECS`, пары `<agent>/<subagent>`):
опечатка или запись на несуществующего субагента — ошибка сборки, а не тихий
фолбэк. Переопределение попадает в `resolved_prompt_template` эффективной
спеки, поэтому `prompt_template`, `_base_metadata` и live-спан получают
реальные `prompt.name = <agent>/<subagent>` и `prompt.version` (`1.0.0` для
конфигурационного текста), а не `unversioned`.

Git остаётся первичным источником истины (код-ревью и тесты); Phoenix может
использоваться как реестр версий в рантайме. Отсутствие коллектора не должно
ломать сборку промпта — fallback на локальный шаблон.

## Изоляция ввода (prompt injection)

- `isolate_user_request(text)` оборачивает сообщение в
  `<user_request trust_level="user_request">`.
- `isolate_untrusted_block(label, text)` — в
  `<{label} trust_level="untrusted_data">` с экранированием закрывающего тега.
- `compose_runtime_user_prompt(user_message, *, memory_context=None)` — live-путь
  `RegistryRunExecutor`: канал инструкций человека отделён от данных. При
  активной файловой памяти туда же передаётся `memory_context` (ядро `MEMORY.md`
  из `FileMemoryContext`) отдельным блоком
  `<memory_context trust_level="untrusted_data">`; продуктовая память идёт в
  system prompt статическим `<product_memory trust_level="reference_data">`.

Системный промпт никогда не является единственным барьером: критические
операции (запись в память, выбор агента, доступ к чужим данным) валидируются
детерминированным кодом на серверной границе.

## Трассировка шаблона

`SystemPromptTemplate` из md-шаблона (`name`/`version`/`description`/`body`)
индексируется по телу: `resolve_system_template(body)` находит версию,
`_prompt_template_for_spec` собирает `PromptTemplateSpec` (для
неверсионированного — `name=spec.name`, `version='unversioned'`), а
`AgentHandle.prompt_template` хранит шаблон; `_base_metadata` кладёт
`prompt_name`/`prompt_version` в metadata спана.
`prompt_trace_context(spec, variables=...)` подключает
`using_prompt_template` из OpenInference и пишет `prompt.name`/`prompt.version`
в активный OTel-спан (`span.set_attribute` best-effort); при
`capture_content=False` значения переменных заменяются на `<REDACTED>`.
`trace_context` дополнительно переносит `prompt_name`/`prompt_version` в
`log_context`, если они есть в metadata спана.

## Границы

`using_prompt_template` подключён к live-пути; ручной/полуавтоматический
LLM-eval промптов (success/partial, violations, tokens, cost) и расширение
Phoenix Evals (траектория, tool-choice, cost per success) остаются в
[plans/plan](../plans/plan.md).

## Тесты

`tests/unit/agent_core/test_system_prompt_loader.py` (контракт md-шаблонов:
fail-closed, побайтовое соответствие спекам, CRLF, кэш),
`tests/unit/agent_core/test_subagent_prompts.py` (PromptRegistry и изоляция),
`tests/unit/test_run_executor.py` (`compose_runtime_user_prompt` в live-пути),
`tests/unit/agent_core/test_prompt_trace_live_span.py`
(`prompt.name`/`prompt.version` в спане и `log_context`).
