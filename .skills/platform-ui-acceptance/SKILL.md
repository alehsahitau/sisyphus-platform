---
name: platform-ui-acceptance
description: >-
  Принимает конкретную сборку Sisyphus Platform по матрице утверждённых
  UX-требований и evidence: PASS, FAIL, BLOCKED, NOT_RUN, WAIVED. Используй
  после ревью и исправлений. Не подменяй ревью, не правь код и не объявляй
  непроверенное успешным.
metadata:
  version: "1.3.0"
  profile: "project-ux"
---

# Platform UI Acceptance

## Роль

Ответь на вопрос: доказано ли соответствие согласованным обязательствам именно
для этой сборки? Приёмка — не ревью и не поиск новых идей.

## Вход

- утверждённые требования с ID;
- проверяемый commit/build ID и окружение;
- результаты ревью и исправлений;
- доступные тесты, browser-сессия и артефакты;
- известные waivers с явным согласованием.

Каждое evidence связывается с commit/build ID и окружением. Иначе можно
принять результат проверки другой версии.

## Статусы

| Статус | Значение |
|---|---|
| `PASS` | есть достаточное evidence |
| `FAIL` | есть подтверждённое несоответствие |
| `BLOCKED` | проверке мешает известная причина |
| `NOT_RUN` | проверка не выполнялась |
| `WAIVED` | есть явное согласованное исключение |

`BLOCKED` и `NOT_RUN` не являются разновидностями `PASS`.

## Методы

Используй то, что фактически доступно:

- версионируемые unit/contract/e2e тесты;
- `make.exe reflex-compile` и `make.exe test-ui` для UI-среза;
- Playwright MCP или `debug-reflex` для exploratory evidence;
- browser assertions на reload, reconnect, отмену, устаревший approval;
- accessibility/performance минимум из `docs/reference/agentic_ux.md`;
- общую модель `docs/reference/agentic_ux.md`.

Exploratory browser session находит проблему; регрессию обнаруживает
версионируемый automated test. Один контур не заменяет другой.

## Порядок

1. Зафиксируй сборку и окружение.
2. Загрузи требования и out of scope.
3. Для каждого требования выбери метод и evidence.
4. Выполни проверки; не маскируй отсутствие среды.
5. Собери матрицу.
6. Отдельно проверь HITL и последствия: до approval данные не изменились,
   применено показанное предложение, повтор не дублирует, устаревшее не
   затирает новое, после reload виден сохранённый результат.
7. Проверь, что серверные права и версии не заменены доступностью кнопки.
8. Верни verdict и условия поставки.

## Project evidence anchors

| Требование | Основные проверки |
|---|---|
| Apply/reject/stale approval | `tests/unit/application/test_hitl_decisions.py`, `tests/integration/test_postgres_hitl_uow.py` |
| Reload и projection | `tests/unit/ui_reflex/test_state_and_components.py`, `tests/e2e/test_reflex_worker_acceptance.py` |
| URL/reload навигации | `tests/unit/ui_reflex/test_workspace_url_sync.py` |
| Run lifecycle и история | `tests/unit/application/test_run_queries.py` |
| UI-сборка и браузер | `make.exe reflex-compile`, `make.exe test-ui` |

## URL/reload matrix

| Проверка | Ожидание |
|---|---|
| Canonical routes | каждый раздел имеет один адресуемый путь |
| Reload | тот же раздел/вариант/разговор после перезагрузки |
| Back/Forward | история не расходится с состоянием |
| Deep link | прямой URL не сбрасывается на default |
| Неизвестный путь | notice + безопасный redirect |
| Чужой variant/conversation | отказ без утечки существования |
| Redirect | используется `rx.redirect`, не `window.location` |
| Query params | обещанные документом параметры восстанавливаются |
| Навигация | `data-nav`/`data-nav-href` синхронны с URL и хоткеями |

Для проверки навигации используй
`tests/unit/ui_reflex/test_workspace_url_sync.py` и browser reload; это
часть acceptance, а не отдельный skill.

Наличие теста не доказывает, что он исполнен; ссылка на тест без прогона —
`NOT_RUN`, а не `PASS`.

## Матрица

| Требование | Метод | Evidence | Статус | Ограничение |
|---|---|---|---|---|

Не объединяй несколько разных контрактов в одну строку `PASS`.

## Выход

```text
Сборка: commit/build + окружение
Матрица требований
Сводка PASS / FAIL / BLOCKED / NOT_RUN / WAIVED
Критические нарушения
Недоступные проверки и причина
Условия поставки и rollback
```

Приёмка не разрешает поставку сама по себе: окончательное разрешение даёт
пользователь.

## Запреты

- Не править product code, tests и baseline во время приёмки.
- Не превращать `BLOCKED` или `NOT_RUN` в `PASS`.
- Не заменять отсутствующее evidence самоотчётом агента.
- Не выдавать скриншот за доказательство сохранения.
- Не принимать mocked backend за интеграцию с настоящим backend.
