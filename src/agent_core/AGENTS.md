# AGENTS.md — `src/agent_core/`

Агентное ядро: deepagents/LangGraph runtime — models, harness, agents
(+middlewares), mcp, registry, prompts, persistence, agent_tracing.
Границы слоёв и карта — корневой `AGENTS.md` (§2); здесь — специфика ядра.

## Гайдбуки deep-agents (обязательны перед ревью и правкой ядра)

При проверке `src/agent_core/**`, middleware, субагентов, памяти и HITL
прочитай Python-дайджест контракта API и частых ошибок (checkpointer, store,
backend, interrupt_on, состав middleware, субагенты, HITL):
`.skills/agent-runtime-engineering/references/deep-agents-python-digest.md`.
Полные verbatim-гайдбуки `.skills/deep-agents-*/SKILL.md` открывай адресно —
секцию по затронутой теме, расхождение с установленной версией, новый
backend/store или HITL-путь. Дайджест не заменяет upstream при глубокой правке.

- Вердикт всё равно по коду и `docs/arch/src_agent_core_*.md`: гайдбук не
  знает ни `HarnessProfile`, ни `AgentSpec`, ни нашей политики HITL.
- Версия `deepagents` зафиксирована `uv.lock`; расхождение upstream-примера
  с установленной версией фиксируй явно и верь версии.
- Ожидаемые требования конфигурации, которые проверяй в коде: агент собран
  через `create_deep_agent`; core-middleware не удаляются (TodoList/
  Filesystem/SubAgent остаются); `StoreBackend` получает `store`; HITL —
  только с `checkpointer`; `interrupt_on` соответствует нашей политике;
  `thread_id` один на весь вызов (`thread_id == conversation_id`).
- `interrupt()`/`HumanInTheLoopMiddleware`: до `interrupt()` никаких
  неидемпотентных мутаций; `GraphBubbleUp` не перехватывается широким
  `except` (инвариант корневого AGENTS.md §3).

## Подсистемы

- `persistence/` — checkpointer/store/пул: детали и Windows-грабли —
  `docs/arch/src_agent_core_persistence.md`.
- `agents/`, `harness/`, `registry/`, `prompts/`, `mcp/`,
  `agent_tracing/` — профильный `docs/arch/src_agent_core_*.md`.
- Правки ядра дополнительно проверяй прогоном
  `uv.exe run pytest tests/unit -q` (ядро покрыто unit-контуром) и
  `uv.exe run python scripts/quality/semantic_noise.py <пути>`.
