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
│                  # async_subagent_rules, default_prompt_registry
└── system/        # md-шаблоны системных промптов (источник текста)
    ├── assistant.md
    ├── support_assistant.md
    ├── research_assistant.md
    ├── memory_curator.md
    ├── skill_curator.md
    ├── async_subagents.md
    └── subagents/workers/{code_worker,data_analyst,doc_analyst,integration_worker}.md
```

## Md-шаблоны системных промптов

Текст системного промпта продуктового агента живёт в
`system/<stem>.md` (ревьюер и async-воркеры — `system/subagents/.../<stem>.md`)
и загружается при импорте `registry/specs.py` (продуктовые агенты) и
`registry/workers.py` (sandbox-воркеры): `AgentSpec.system_prompt`,
`PreActionReviewerSpec.system_prompt` и `AsyncSubAgentSpec.system_prompt` —
результат `load_system_prompt(...)`.

Контракт шаблона (fail-closed на сборке):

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

Правила фонового делегирования регистрируются отдельно под именем
`async_subagents.rules` из `system/async_subagents.md` и выдаются
`async_subagent_rules()`; `DurableSubAgentMiddleware` добавляет их в системный
промпт один раз.

## Промпты ревьюера и async-воркеров

Промпты субагентов живут только в md-шаблонах `system/subagents/...` и
загружаются спеками (`PreActionReviewerSpec.system_prompt`,
`AsyncSubAgentSpec.system_prompt`). Runtime-переопределения
`[subagent_prompts]` и методы `PromptRegistry` для них удалены вместе с
синхронным делегированием. Промпты воркеров (`system/subagents/workers/*.md`)
остаются каноническими md-файлами; версия и имя попадают в
`prompt_template`/`_base_metadata` через `resolve_system_template`.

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
`tests/unit/agent_core/test_async_subagents.py` (правила
`async_subagents.rules` и шаблон `system/async_subagents.md`),
`tests/contract/test_sync_subagents_disabled.py` (удаление
`[subagent_prompts]` и sync-делегирования),
`tests/unit/test_run_executor.py` (`compose_runtime_user_prompt` в live-пути),
`tests/unit/agent_core/test_prompt_trace_live_span.py`
(`prompt.name`/`prompt.version` в спане и `log_context`).
