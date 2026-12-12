# Пакеты skills

Пакет — минимальный набор skills для одной области и фазы. Загружай **один
пакет**, а не весь каталог. Жёсткий лимит — **не более 10 skills одновременно**;
если задача требует больше, раздели её по фазам или вернись в `context-map`.

Пакеты не отменяют обязательные локальные `AGENTS.md` и не расширяют
полномочия.

## Как выбирать

1. Определи область: context, orchestration, runtime, backend, UX, env/ops,
   audit.
2. Определи фазу: design, build, verify, review.
3. Возьми ровно один пакет ниже; при смене фазы замени пакет, а не дублируй.
   Исключение — `orchestration`: он добавляет один пакет ведущей области,
   но не все доменные пакеты.
4. Если задача пересекает две области, сначала выполни общий контракт, затем
   загрузи второй пакет и не держи больше 10 skills.

## Пакеты

### `context-change` — карта и skills

Когда: создание/аудит/рефакторинг skills, маршрутизации, границ
`AGENTS.md`/`SKILL.md`, устранение дублирования.

- `context-map` (уже загружен; не перечитывай тело)
- `context-tree-design`
- `skill-engineer`

Скиллы этого пакета — для coding-агентов репозитория. Промпты, tool-описания,
контракты саб-агентов и Agent Skills продуктовых агентов — пакет `runtime`
(`prompt-and-skill-architect`).

### `orchestration` — крупные задачи и subagents

Когда: задача распадается на 2+ независимых кластера, нужен параллельный
research, несколько worker или независимый review.

- `personal-orchestrator`
- `verify-change` (devtools; доступен при подключённом toolkit)

Оркестратор не загружает все доменные пакеты. Он берёт этот пакет и один
пакет ведущей области; остальные кластеры получают контекст через researcher
и загружают свой пакет в worker'е. Доменный пакет не заменяет
`personal-orchestrator`, а `personal-orchestrator` не заменяет доменный
router.

Ведущая область — та, что владеет замороженным общим контрактом или несёт
наибольший риск. Если неясно, выбери область контракта, а не UI.

`verify-change` лежит в `devtools/agent/skills/`, а не в `.skills/`.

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
  `.skill-lab/<change-id>/`; скиллы coding-агентов — пакет `context-change`)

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

### Вне пакетов

Это не leaf-скиллы области, а обязательные входы или процедуры по команде:

- `personal-agent` — дисциплина работы; грузится до каталога, первым шагом
  старта (корневой `AGENTS.md`);
- `ub-mode` — сокращённые принципы правок; включается командой `/ub-mode`
  или прямым запросом пользователя;
- `context-map` — bootstrap resolver, уже загружен к моменту выбора пакета.

`platform-code-review` входит в `audit`, потому что процедура ревью — такой же
самостоятельный результат, как диагностика: её загружает ревью-саб-агент или
агент, которому поручена самопроверка в отдельном контексте.

## Запреты

- Не загружай несколько пакетов «на всякий случай».
- Не добавляй leaf skill только потому, что он упомянут в обсуждении.
- Не превышай 10 активных skills; при конфликте приоритет у обязательного
  локального контракта и фазы.
- Не устанавливай новые skills и не меняй host config как побочный эффект.
