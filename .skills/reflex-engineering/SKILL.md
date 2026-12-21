---
name: reflex-engineering
description: >-
  Проектирует, изменяет, диагностирует и проверяет Reflex UI Sisyphus Platform:
  State, Events, Vars, components, отображение run/HITL/history,
  browser acceptance и Reflex runtime. Используй для глубокой UI-правки
  и ревью соответствующих контрактов. Не применяй только из-за упоминания
  интерфейса в общей продуктовой задаче.
metadata:
  version: "1.3.0"
  profile: "project-router"
---

# Reflex Engineering

## Вход

Прочитай `src/ui_reflex/AGENTS.md`.
Установи версию Reflex по manifests и lockfile.

Для глубокой правки выполняй установленный локальным AGENTS.md порядок:
карта официальной документации, затем релевантные руководства.
Не проектируй framework-specific поведение по памяти.

## Выбор контекста

Определи тип задачи:

- State + Events + Vars;
- Components + Styling;
- frontend/backend boundary;
- run/HITL/history projection;
- process management;
- Python environment;
- browser acceptance.

Проверь доступные `reflex-*` skills.
Загружай специализацию по реальной необходимости, если локальный контракт
не требует более строгого набора.

Не используй environment setup skill для обычной правки компонента.
Не используй process management skill, если процессы не нужно диагностировать
или запускать.

Для сложного поведения ищи пересечения релевантных разделов документации,
но не читай всю документацию заранее.

## UX/UI workflow

Изменение пользовательского сценария проходит через проектные skills:

- `platform-ux-spec` — UX-контракт, состояния и acceptance criteria;
- `platform-reflex-ui` — компоненты, токены и реализация в Reflex;
- `platform-ui-review` — независимое read-only ревью;
- `platform-ui-acceptance` — матрица требований и evidence.

Общая модель состояний — `docs/reference/agentic_ux.md`.
`reflex-docs` используется для framework-контекста. Внешние design-craft,
browser и quality skills не вендорены: Playwright MCP и `agentic_ux.md`
покрывают evidence, accessibility и performance.

## Границы

UI остаётся адаптером.
Изменение UI не разрешает переносить бизнес-правила в состояние интерфейса.

При изменении событий используй канонический контракт `docs/reference/events.md`.
Подключи `agent-runtime-engineering`, если затронут runtime-контракт, и
`platform-postgres-runtime` / `platform-db-lifecycle`, если затронут data
contract. Это условные cross-links, не автоматический `requires`.

Не дублируй канонические контракты внутри этого skill.

## Выполнение

1. Определи наблюдаемое пользовательское поведение.
2. Установи источник состояния и канал событий.
3. Проверь существующий паттерн проекта.
4. Выбери необходимые framework references.
5. Реализуй изменение и failure states.
6. Выполни проверки из project instructions.
7. Обнови затронутую документацию и дождись review.

Для debugging можно выбрать доступный `debug-reflex` только после чтения
его инструкции и проверки devtools-контракта.

## Завершение

Разделяй:

- статически прочитанный код;
- успешную компиляцию;
- unit/contract checks;
- browser acceptance;
- проверки, которые не запускались.

Не выдавай один вид evidence за другой.
Не останавливай чужие процессы ради собственного прогона.
