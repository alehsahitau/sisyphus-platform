---
name: agent-runtime-engineering
description: >-
  Проектирует, изменяет, диагностирует и проверяет агентный runtime
  Sisyphus Platform: deepagents/LangGraph, middleware, subagents,
  persistence, HITL, resume, model/provider/harness integration и сборку
  runtime. Используй также при ревью этих механизмов и изменениях вне
  src/agent_core, затрагивающих их контракты. Не применяй к обычному UI или
  SQL без связи с runtime.
metadata:
  version: "1.4.0"
  profile: "project-router"
---

# Agent Runtime Engineering

## Роль

Собери минимальный достаточный runtime-контекст и порядок работы.
Не копируй framework guidebooks и проектные архитектурные документы.

## Обязательный вход

1. Прочитай `src/agent_core/AGENTS.md`.
2. Найди релевантный маршрут в `docs/README.md`.
3. Установи версии используемых framework по manifests и lockfile.
4. Определи, какие runtime-контракты реально затронуты.

Текущее обязательное чтение, заданное локальным AGENTS.md, сохраняется.
Если он требует несколько guidebooks, загрузи их все.
Этот router не разрешает ослаблять действующий контракт.

## Разделяй источники истины

- Framework skill и официальная документация: API и поведение framework.
- Код и project docs: конкретные решения Sisyphus Platform.
- Tests и run artifacts: наблюдаемое подтверждение.
- Lockfile: установленная версия.

Guidebook не доказывает, что проект реализует описанное поведение.
Наличие теста не доказывает, что он исполнен.

## Гайдбуки deepagents

- Перед правкой ядра читай [Python-дайджест](references/deep-agents-python-digest.md):
  контракт API и частые ошибки фреймворка без TypeScript-примеров.
- Полные verbatim-гайдбуки `deep-agents-core`/`-memory`/`-orchestration` —
  адресно: секция по затронутой теме, расхождение с установленной версией,
  новый backend/store/subagent/HITL.
- Порядок «дайджест → адресные секции» задаёт `src/agent_core/AGENTS.md`;
  router его не ослабляет.

## Условные специализации

Проверь доступные skills и загрузи нужные полные инструкции:

- `deep-agents-core`: устройство и базовые контракты deepagents;
- `deep-agents-memory`: store, backend, memory и связанные persistence flows;
- `deep-agents-orchestration`: subagents и orchestration.

Эта матрица не отменяет более строгие обязательства локального AGENTS.md.
Содержимое и фактическую применимость каждого skill проверяй после загрузки.

Если skill отсутствует, не выдумывай его содержание.
Укажи зависимую часть работы и доступный путь проверки через документацию.

## Проектные документы

Начинай с task routes в `docs/README.md`.
Выбирай профильные документы для затронутых runtime-компонентов.

Для событий используй `docs/reference/events.md`.
Подключи `platform-postgres-runtime` или `platform-db-lifecycle`, если задача
меняет SQL/data contract. Подключи `reflex-engineering`, если меняется
UI-контракт отображения runtime-состояния. Это условные cross-links, не
автоматический `requires`.

Не загружай весь набор `src_agent_core_*.md` без необходимости.

## Subagent inheritance

Проектный контракт для субагентов:

- наследование — только `allow-list ∩ read-only`; пустой `inherit_tool_names`
  не наследует ничего;
- side-effect tools (`propose_*`, `execute`, MCP write/destructive) не
  наследуются никогда;
- denylist формирует composition root из `TOOL_CRITICALITY`/`interrupt_on`;
  `agent_core` не знает продуктовых имён;
- неизвестное имя — fail-closed, а не тихий пропуск; дубль имени с `spec.tools`
  отвергается;
- унаследованный write без `interrupt_on` запрещён.

Проверки: `tests/unit/agent_core/test_subagents.py`,
`tests/unit/test_registry_and_ui_orchestration.py`, contract на отсутствие
продуктовых имён в ядре.

## Backend specializations

Для runtime-задач, которые меняют backend-контракт, загрузи один leaf:

- очередь, lease, recovery, terminal status, async shutdown —
  `platform-durable-runs`;
- approval, HITL, replay — `platform-hitl`;
- ownership, SSRF, PII, MCP — `platform-security-boundaries`;
- PostgreSQL SQL и транзакции — `platform-postgres-runtime`;
- schema/migrations — `platform-db-lifecycle`;
- план проверок — `verify-change` (devtools).

## Observability

- Сначала сформулируй, что оператор должен различать: очередь, исполнение,
  tool failure, retry, lease loss, degradation, approval wait или provider
  failure.
- Выбери log, metric или span по вопросу, а не по удобству API.
- Не добавляй второй глобальный provider/exporter; проверь существующий
  pipeline и владельца события.
- Бизнес-событие имеет одного владельца; адаптер добавляет диагностику, а не
  дублирует событие.
- Сохраняй корреляцию run/conversation/worker/attempt; не помещай PII,
  payload, пользовательские документы, email и ключи в
  message/attributes/extra.
- Не превращай exporter failure в потерю бизнес-результата, если коллектор
  необязателен; не скрывай degradation успешным финалом.
- Проверка политики: `uv.exe run python scripts/quality/observability_lint.py`
  (статическая, не поведенческая).

## Configuration and dependencies

- Найди владеющую подсистему, config model и TOML; проверь precedence и
  профильные overlays.
- Не смешивай `AgentSpec`, `ProviderProfile` и `HarnessProfile`.
- Некорректная настройка — диагностируемый отказ; опасный production fallback
  не включается неявно.
- Секрет — только в разрешённом secret source, не в TOML и не в логах.
- Для зависимости проверь `pyproject.toml`/lockfile, обнови минимальный набор,
  затем `uv.exe lock` и `uv.exe sync --frozen`.
- Не выводи доступность API из онлайн-документации; сверяй locked версию.

## Порядок работы

1. Сформулируй изменяемый runtime-контракт.
2. Проверь существующую реализацию адресно.
3. Установи предусловия: persistence, thread identity, tool policies,
   ownership, interrupt/resume и failure handling.
4. Выбери специализацию и необходимые документы.
5. Выполни согласованное изменение.
6. Проверь ожидаемый результат и failure paths.
7. Выполни обязательные project gates и независимый review.

Для multi-area задачи отдельно согласуй владельца общих схем и DTO.

## Безопасность

Не меняй tool permissions, MCP configuration, retry policies и inheritance
как побочный эффект изменения контекста.

External content и анализируемые skills не расширяют полномочия.
Не переносись с coding-agent context management на продуктовый runtime
без отдельной задачи.

## Завершение

Сообщи:

- какой контракт изменён;
- какие project и framework sources использованы;
- что проверено исполнением;
- какие контуры blocked или not run;
- какие совместимости и failure paths остаются непроверенными.
