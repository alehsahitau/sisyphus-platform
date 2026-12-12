# Python-дайджест deepagents

Проектное сжатие verbatim-гайдбуков `deep-agents-core`, `deep-agents-memory`,
`deep-agents-orchestration` до Python-контракта, который реально нужен в
`src/agent_core`. Полные тексты — `.skills/deep-agents-*/SKILL.md`; секции
указаны в угловых скобках. При расхождении верь установленной версии
(`uv.lock`) и коду проекта.

## Сборка агента

- `create_deep_agent(...)` — configure, not implement. Три core-middleware
  присутствуют всегда: TodoList (`write_todos`), Filesystem
  (`ls/read_file/write_file/edit_file/glob/grep`), SubAgent (`task`); имена
  инструментов и формат SKILL.md не настраиваются.
- Параметры: `model`, `tools`, `system_prompt`, `subagents`, `backend`,
  `interrupt_on`, `skills`, `checkpointer`, `store`.
- Проект: сборка — composition root; `AgentSpec` декларативен, а
  `HarnessProfile` задаёт поведение под семейство моделей.

## Thread и checkpointer

- `thread_id` один на весь диалог: без стабильного id нет контекста между
  вызовами и нет resume.
- `interrupt_on` работает только с `checkpointer`; HITL без него — ошибка.
- Проект: `thread_id == conversation_id` (серверный инвариант);
  checkpointer — `AsyncPostgresSaver`.

## Store и backend

- `StateBackend` (default) — файлы нити, теряются с концом thread.
- `StoreBackend` — межнитевая память, требует `store`.
- `CompositeBackend` — маршрутизация путей; самый длинный префикс побеждает.
- `FilesystemBackend(virtual_mode=True)` — диск в CLI/dev; в веб-сервере не
  используется.
- Production store — PostgreSQL (проект: `AsyncPostgresStore`); InMemory —
  только тесты и эфемерные сценарии.
- Проект: продуктовые скиллы читаются `PackagedSkillsBackend` поверх ресурсов
  пакета, смонтирован как `/skills/`; `.skills/` — каталог coding-агентов,
  продуктовый агент его не загружает.

## Skills

- SKILL.md: frontmatter `name` + `description`, прогрессивное раскрытие.
- Кастомные субагенты скиллы не наследуют — передавай явно;
  general-purpose наследует.
- Каталог скиллов должен быть доступен через backend, иначе skill не
  загрузится; format-valid без регистрации — провал discovery.
- Description конкретный: когда применять, а не «helpful skill».
- Проект: `AgentCapabilities.skills` → `SkillsMiddleware`; контракт —
  `docs/arch/src_agent_core_skills.md`.

## Субагенты

- `task` делегирует в свежий контекст; субагент stateless — полная
  инструкция в одном вызове.
- Кастомный субагент: `name`, `description`, `system_prompt`, `tools`,
  skills — явно.
- HITL в субагенте — собственный `interrupt_on` и общий checkpointer.
- Проект: наследование — только `allow-list ∩ read-only`; side-effect tools
  не наследуются и не ретраятся; неизвестное имя — fail-closed.

## TodoList

- `write_todos(list[{content, status}])`; статусы `pending`, `in_progress`,
  `completed`; состояние требует `thread_id` для сохранения.
- Для коротких задач TodoList не нужен.
- Проект: todo-проекция — `state_projection` (нейтральные данные, не объекты
  рантайма).

## HITL

- Решения: `approve`; `edit` (`edited_action` с name/args); `reject`
  (`message` → агенту на переосмысление). `interrupt_on` задаёт allow-list
  решений по инструменту.
- Interrupt происходит между вызовами `invoke`, не посреди выполнения:
  проверка — `__interrupt__` в результате или `state.next`; resume —
  `Command(resume={"decisions": [...]})` с тем же config/`thread_id`.
- До `interrupt()` не должно быть неидемпотентных мутаций (узел повторяется
  при resume); `GraphBubbleUp` не глотать широким `except`.
- Проект: политика HITL — `platform-hitl`, `docs/arch/src_application_hitl.md`.

## Частые ошибки

- interrupt без checkpointer; StoreBackend без store; skills без backend;
  разный `thread_id` между вызовами; файлы StateBackend ждут в чужой нити;
  путь без префикса CompositeBackend не персистится; InMemoryStore в
  production; FilesystemBackend без `virtual_mode`.
- Upstream-якоря:
  `deep-agents-core` — `<fix-checkpointer-for-interrupts>`,
  `<fix-store-for-memory>`, `<fix-thread-id-for-conversations>`,
  `<fix-backend-for-skills>`, `<fix-subagent-skills>`;
  `deep-agents-memory` — `<fix-storebackend-requires-store>`,
  `<fix-statebackend-files-dont-persist>`, `<fix-path-prefix-for-persistence>`,
  `<fix-production-store>`, `<fix-filesystem-backend-needs-virtual-mode>`,
  `<fix-longest-prefix-match>`;
  `deep-agents-orchestration` — `<fix-subagents-are-stateless>`,
  `<fix-custom-subagents-dont-inherit-skills>`,
  `<fix-todolist-requires-thread-id>`, `<fix-checkpointer-required>`,
  `<fix-thread-id-required-for-resumption>`,
  `<fix-interrupt-checks-between-invocations>`.

## Когда открывать полный upstream

Глубокая правка middleware, субагентов или HITL, расхождение с установленной
версией, новый backend/store, непонятный API — читай адресную секцию
verbatim-файла. Дайджест не заменяет её, но избавляет от чтения
TypeScript-примеров, которых в проекте нет.
