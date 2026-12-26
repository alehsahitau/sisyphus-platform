# Пакеты skills

Пакет — минимальный набор skills для одной области и фазы. Загружай **один
пакет**, а не весь каталог. Жёсткий лимит — **не более 10 skills одновременно**;
если задача требует больше, раздели её по фазам или вернись в `context-map`.

Пакеты не отменяют обязательные локальные `AGENTS.md` и не расширяют
полномочия.

## Как выбирать

1. Определи область: runtime, backend, ux, reflex-process, audit.
   `context-map` — обязательный вход вне пакетов.
2. Определи фазу: design, build, verify, review.
3. Возьми ровно один пакет ниже; при смене фазы замени пакет, а не дублируй.
4. Если задача пересекает две области, сначала выполни общий контракт, затем
   загрузи второй пакет и не держи больше 10 skills.

## Пакеты

### `runtime` — агентное ядро

Когда: `src/agent_core`, middleware, subagents, persistence, HITL, providers;
проектирование/аудит промптов, tool-описаний, контрактов саб-агентов и
Agent Skills для продуктовых агентов.

- `agent-runtime-engineering`
- `deep-agents-core`
- `deep-agents-memory`
- `deep-agents-orchestration`
- `prompt-and-skill-architect` (условный leaf — промпты, tool-описания,
  контракты саб-агентов и Agent Skills продуктовых агентов под конкретную
  модель и харнесс; привязка слоёв к этому репозиторию — его
  `references/target-runtime-sisyphus.md`; кандидаты и eval-артефакты —
  `.skill-lab/<change-id>/`)

Локальный `src/agent_core/AGENTS.md` требует до правки ядра Python-дайджест
гайдбуков (`agent-runtime-engineering/references/deep-agents-python-digest.md`);
полные verbatim-гайдбуки `deep-agents-*` — адресно по затронутой секции.

### `backend` — backend, SQL и durable execution

Когда: use case, repository, транзакции, миграции, run lifecycle, approval,
security boundaries или приёмка backend-изменения.

- `platform-postgres-runtime`
- `platform-db-lifecycle`
- `platform-durable-runs`
- `platform-hitl`
- `platform-security-boundaries`
- `verify-change` (devtools; доступен при подключённом toolkit)

Веди вертикальный срез `вход → use case → port → adapter → storage/внешний
сервис → результат`; новую абстракцию добавляй только под конкретную
обязанность.

### `ux` — UX/UI

Когда: пользовательский сценарий, компоненты, Reflex-реализация, ревью или
приёмка UI.

- `platform-ux-spec`
- `platform-reflex-ui`
- `platform-ui-review`
- `platform-ui-acceptance`
- `reflex-docs`

### `reflex-process` — запуск и окружение

Когда: нужно компилировать, запускать, перезапускать или диагностировать
Reflex-процесс либо разобраться с Python-окружением.

- `reflex-engineering`
- `reflex-process-management`
- `reflex-setup-python-env`

### `audit` — проверки и расследование

Когда: аудит зависимостей/производительности, разбор run, воспроизведение
UI-бага или независимое ревью изменений.

- `audit-project`
- `investigate-run`
- `debug-reflex`
- `platform-code-review`
- `verify-change`

Devtools skills (`investigate-run`, `debug-reflex`, `verify-change`) доступны
только при подключённом `devtools/agent/skills`.

### `sync` — синхронизация с Sisyphus

Когда: перенос среза изменений из read-only источника Sisyphus в платформу,
повторный синк или разбор застрявшего этапа синхронизации.

- `sync-sisyphus`

Инструменты этапа — `python -m devtools.sync` (`make sync-*`), правила и
состояние — `devtools/sync/sync_rules.toml` и `devtools/sync/sync_state.toml`,
устройство пакета — `docs/arch/devtools_sync.md`.

### Вне пакетов

Это не leaf-скиллы области, а обязательный вход:

- `context-map` — bootstrap resolver, уже загружен к моменту выбора пакета.

Правка самих скиллов репозитория (`.skills/`) — не штатный workflow разработки;
валидация и lock-check выполняются утилитами `.skills/tools/skillcheck.py` и
`.skills/tools/skill_lock.py`.

`platform-code-review` входит в `audit`, потому что процедура ревью — такой же
самостоятельный результат, как диагностика: её загружает ревью-саб-агент или
агент, которому поручена самопроверка в отдельном контексте.

## Запреты

- Не загружай несколько пакетов «на всякий случай».
- Не добавляй leaf skill только потому, что он упомянут в обсуждении.
- Не превышай 10 активных skills; при конфликте приоритет у обязательного
  локального контракта и фазы.
- Не устанавливай новые skills и не меняй host config как побочный эффект.
