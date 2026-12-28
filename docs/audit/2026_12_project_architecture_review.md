# Ревью проекта 2026-12: архитектура, большие файлы, сборка

**Снимок:** HEAD `75ea521` (`git cat-file -t` = commit). Рабочее дерево содержит
параллельный workstream (support assistant, model args); аудит читал HEAD, чужие
изменения не учитывались.
**Метод:** четыре независимых read-only аудитора — Beam Contributor `#max`,
Hy4 Flash `#high`, GLM-5.3 `#high` и оркестратор. Runtime, браузер, CI и
integration-контур не запускались; выводы статические, с проверкой ключевых
находок по коду.
**Границы:** без UI-эстетики, без повторного аудита только что закрытого P1
observability; домен и SQL проверялись выборочно.

**Сверка 2026-12-21 (после синка `977243c..6b9693e7 + 32b27719`).**
Python 3.14.10 — единственный интерпретатор; `mypy`/`typings/`/
`ty-baseline.json` удалены, type-check — `ty` strict full-scope (blocking),
CI — 10 job-ов; внедрены `module_size` (порог 1000 строк, `MONOLITHS` пуст) и
паттерны распила; `WorkspaceState`/UI-компоненты/`projection/chat.py`/
`run_repository_postgres.py` распилены, `db/catalog.toml` — 39 таблиц на дату
сверки (сейчас 40 после memory v2/fork; 34 `app.*` + 6 `langgraph.*`); `save_resume_budget` удалён, бюджет паузы
сливается в `finalize`. Открытые пункты — по коду на дату сверки и в
[plan](../plans/plan.md).

> **Актуализация 2026-12-28 (HEAD `e5eb185`).** Документ — исторический срез
> 2026-12-19; явно устаревшие факты исправлены/помечены по месту: все 10 CI-jobs
> (`gate`, `ty`, `devtools-agent`, `coverage`, `db-gate`, `coverage-db`,
> `restore-drill`, `browser-acceptance`, `schema`, `audit`) идут на 3.14.10;
> type-check — `ty==1.5.0` blocking full-scope (`src tests scripts devtools/audit
> devtools/sync` и `devtools/agent` отдельным проектом), `mypy` в проекте
> отсутствует. Prebuilt-фронтенд с manifest используется `make up`/E2E
> (`--prebuilt`); Docker/`make reflex-run` остаются на legacy
> `reflex run --env prod` — backend-only prebuilt-образ остаётся backlog.

## 1. Итог

Проект архитектурно здоровее, чем выглядит по размеру: слои разделены, contract
test ловит протечки, durable run и HITL имеют явные инварианты, CI покрывает
не только unit, но и schema/restore/browser. Главный долг — **не ошибки слоёв,
а концентрация ответственности**: несколько файлов на 900–2300 строк,
god-`WorkspaceState`, дублирование SQL финализации и CI-прогонов. Это
замедляет ревью, повышает риск регрессий и стоимость изменений.

P1-находок нет. P2 — структурные и эксплуатационные; P3 — гигиена.

## 2. Топ-5 улучшений

1. **Разбить `WorkspaceState`** (2316 строк, 99 полей, 51 `@rx.var`,
   86 event-хендлеров) на section-scoped `rx.State`. Самый большой выигрыш для
   тестируемости и параллельной разработки.
2. **CI-гигиена одним коммитом:** уникальное имя coverage-артефакта, слияние
   `gate` и `coverage`, `concurrency`. Сейчас unit/contract исполняются до 5 раз
   за PR, а matrix-ноги падают на одинаковом имени артефакта.
3. **Разгрузить backend-монолиты:** `run_store_postgres.py` (1681 строка,
   три класса, два почти одинаковых upsert `run_metrics`),
   `assembly.create_app_container` (605 строк), `worker_execution.py` (898),
   `agent_tracing/tracing.py` (975).
4. **Убрать ежеpoll-овое зеркало `ChatView` → state** при активном
   интервале 0.12 с; dirty-writes приватных полей `_sync` не подтвердились.
5. **Привести стенд к заявленному профилю:** `STAND_WORKERS` и число
   run-worker'ов, restart-политики, healthcheck PgBouncer, `chown -R /app`
   в Dockerfile.

### Быстрые победы (S)

- `except GraphBubbleUp: raise` перед широким `except` в executor — закрывает
  латентное нарушение инварианта.
- Уникальное имя coverage-артефакта по `matrix.python-version`.
- `chown app:app /app` без `-R` + `COPY --chown` для кода.
- `STAND_WORKERS` как общий счётчик (или дефолт 1) + правка `deployment.md`.
- Удалить мёртвый `_desktop_only`; уже сделано в S-срезе.
- Добавить `concurrency` и Playwright-кеш в workflow; `typecheck-ty` в `.PHONY`.

## 3. Находки

### 3.1. UI и границы application

| Sev | Файл:строка | Находка | Влияние | Что делать |
|---|---|---|---|---|
| P2 | `src/ui_reflex/workspace/state.py:121-2312` | 99 полей, 51 var, 86 event-хендлеров в одном `rx.State`; reset аккаунта перечисляет ~50 полей вручную | Любое событие несёт всё состояние; разделы не изолированы; тесты знают все поля | `ShellState` + section-scoped states с собственным reset |
| P2 | `workspace/state.py:22`, `chat/state.py:381,1253-1258` | `WorkspaceState` импортирует `ChatState`; чат отвечает ленивым импортом и вызывает приватный `_enabled_mcp_secrets_for_run`; `_principal()` продублирован | Скрытая двусторонняя связь; правило principal/MCP-секретов в двух копиях | Вынести principal и run-secrets в application query/service |
| P2 | `projection/chat.py:228-246`, `chat/state.py:1379-1417` | `ChatView` (18 полей) копируется в `_view()`, затем в `_sync()` на каждом опросе | Двойной O(N) копий 8 раз/с при активном запуске | Один backend-источник; либо генерация `_view/_sync` из `dataclasses.fields` + contract-тест |
| P2 | `chat/state.py:59-63`, `follow.py:33-35`, `projection/chat.py:70-78`, `projection/workspace.py:54-78`, `application/runs/queue.py:48` | Одно состояние запуска описано пятью наборами terminal/busy/queueable/stop и двумя картами статус→ключ/тон | Новый статус правится в 5 местах | Методы `RunStatus` + одна карта в projection |
| P3 | `workspace/sections/{docs,mcp,memory,settings,approvals,lifecycle,research,tokens}.py` | 8 копий `_locale`, 5 копий `_notify` | Размножение тривиальных правил | `workspace/sections/common.py` |
| P3 | `chat/components.py:31`, `workspace/components/shell.py:49` | `_desktop_only()` не вызывается; `_sidebar_display()` дублирует breakpoints | Мёртвый код | Удалить/один helper в `design/layout.py` |
| P3 | `tests/contract/test_clean_architecture_contracts.py:53-61` | Allowlist суффиксов `_service/_query/_use_case` проверяет имя, а не тип; UI ходит в `auth_service` | Будущий адаптер с удачным именем пройдёт гейт | Явный список или проверка application-порта |

### 3.2. Backend, persistence, runtime

| Sev | Файл:строка | Находка | Влияние | Что делать |
|---|---|---|---|---|
| P2 | `infrastructure/agent_runtime/executor.py:553` | Широкий `except Exception` после `GraphInterrupt`/`GraphDrained`/`GraphRecursionError` поймает базовый `GraphBubbleUp` и превратит служебный control-flow в `failed` | Нарушает инвариант «GraphBubbleUp не глотается широким except»; сейчас не воспроизводится, станет достижимо при базовом `GraphBubbleUp` из middleware/графа | `except GraphBubbleUp: raise` перед широким except + regression с базовым исключением |
| P2 | `infrastructure/persistence/runs/run_store_postgres.py` | 1681 строка, три класса (repository/event store/finalizer), `_finalize_once` 236 строк, два почти одинаковых `INSERT ... app.run_metrics` (`:1201`, `:1574`) | Сложно ревьюить; SQL-правка требует двух синхронных изменений | Разделить по классам; общий SQL-фрагмент/хелпер метрик |
| P2 | `bootstrap/factories/assembly.py:288` | `create_app_container` — 605 строк линейной сборки | Любая подсистема правит общий файл; конфликты и пропущенная проводка | Фабрики по подсистемам (`runs`, `memory`, `mcp`, `ui`) |
| P2 | `application/runs/worker_execution.py` | 898 строк: `_DeltaBuffer`, stop-reasons, checkpoint/HITL-диспетчер, stream/queue/cancel | Высокая связность и риск при правке отмены/стеринга | Вынести delta-buffer и stream-протокол в отдельные модули |
| P2 | `agent_core/agent_tracing/tracing.py` | 975 строк: setup/provider, periodic flush, masking exporter/processor, span masking | Маскирование PII и lifecycle провайдера меняются в одном файле | `masking.py` + `provider.py` + `flush.py` |
| P2 | `infrastructure/persistence/runs/run_store_postgres.py:898-951` | Идемпотентная ветка `transition` ищет запуск по `run_id` и возвращает его при совпадении статуса, не проверяя `worker_id`/`attempt` | Stale-попытка получает «успех» перехода | Проверять владельца и в идемпотентной ветке; regression на stale attempt |
| P3 | `infrastructure/persistence/runs/run_store_postgres.py:704-715` | `save_resume_budget` не вызывается production-путём, но кодирует слияние `budget` с `decisions`; финализатор делает то же в одной транзакции, in-memory адаптер использует этот метод как seam | Удаление потеряло бы явный контракт и integration-тест; при подключении нужен lease/attempt guard | Оставлен осознанно; при появлении production-вызова добавить владельца |
| P3 | `infrastructure/persistence/runs/run_store_postgres.py:624` | `list_claimable` считает `count(*) running` коррелированным подзапросом на каждого кандидата; лимит по умолчанию 5, поэтому подзапрос выполняется | O(n·m) на polling claim'а при росте числа runs | Оконная функция/отдельный агрегат по user_id |
| P3 | `src/` (9 циклов импорта) | Циклы `masking.settings↔rules`, `agent.factory↔subagents`, `models.settings↔args`, `ui chat.state↔workspace.state`, bootstrap-фабрики | Циклы разорваны `TYPE_CHECKING`/lazy import; связность высокая | Для UI — application-сервис; остальные — осознанные исключения с комментарием |
| P3 | `agent_core/models/factory.py:59`, `harness/profiles.py:61`, `agent_tracing/tracing.py:66` | Процессно-глобальные кэши/реестры (`_MODELS`, `_REGISTERED_PROFILES`, `_HANDLE`) с ручным reset; ключ модели версионирован fingerprint, но старые ключи не вытесняются | Изоляция тестов и горячая смена конфига зависят от порядка вызовов | Явный reset-хук/versioned key с ограничением размера; документировать lifetime |
| P3 | `application/tasks/run_handler.py:41-47` | Unified task path вызывает `RunWorker.process` мимо `_trace_scope`/`_process_guarded` | В `SISYPHUS_UNIFIED_TASK_WORKER` нет спана/лог-контекста и `run_id` в логе падения | Обернуть process в worker scope или использовать guarded-метод |

### 3.3. Сборка, CI, Docker, зависимости

| Sev | Файл:строка | Находка | Влияние | Что делать |
|---|---|---|---|---|
| P2 | `.github/workflows/audit.yml:79-104` | Matrix `coverage` обе ноги загружают артефакт с одним именем `coverage-report`; v4 запрещает одинаковые имена | Красный coverage на каждом PR | `coverage-report-${{ matrix.python-version }}` |
| P2 | `audit.yml:14-104` | `gate` и `coverage` дважды на двух ногах исполняют один и тот же unit/contract; плюс `coverage-db` | До 5 прогонов одного набора за PR | Слить gate+coverage; gate — статика, coverage — тесты с порогом |
| P2 | `Dockerfile:41-43` | `chown -R app:app /app` после `uv sync` перезаписывает весь `.venv` в новый слой | Образ хранит venv дважды; каждая правка `src` копирует сотни MB | `chown app:app /app` без `-R` + `COPY --chown` для кода |
| P2 | `Makefile:50,136` vs `docs/arch/deployment.md:97` | `STAND_WORKERS=2` масштабирует `run-worker-2` до 2, плюс `run-worker-1` = 3; docs обещают 2, `STAND_WORKERS=1` даёт 2, а не 1 | Стенд выходит за профиль пула 2×10 | Общий счётчик воркеров или дефолт 1 + правка docs |
| P2 | `compose.prod-like.yml:53-354` | `restart` только у S3; postgres, pgbouncer, UI, workers, phoenix, nginx без политики | Стенд не переживает reboot/crash | `restart: unless-stopped` для долгоживущих |
| P2 | `.github/workflows/audit.yml` (все job) | Нет `concurrency`; Playwright-кеш не настроен. Кеш uv при этом включён по умолчанию (`setup-uv@v5`, GitHub-hosted) — замечание GLM про `enable-cache` снимается | Параллельные пуши дублируют полный прогон; Chromium качается заново | `concurrency` + кеш `~/.cache/ms-playwright` |
| P2 | `compose.prod-like.yml:84-99,191,217` | У pgbouncer нет healthcheck; UI/workers зависят `service_started` | Гонка старта: приложение подключается до готовности пулера | TCP-healthcheck + `service_healthy` |
| P3 | `Dockerfile` (UI-stage) | Node/npm/Bun остаются в UI-образе; prod-процесс пересобирает frontend при старте (`make up`/E2E уже на `--prebuilt`) | Рестарт UI — минута; лишние сотни MB | Предсборка `reflex export` + backend-only запуск (Docker — backlog) |
| P3 | `pyproject.toml` | Закрыто на 2026-12-28: mypy в проекте отсутствует; type-check — `ty==1.5.0` blocking full-scope (`python-version = "3.14"`), runtime и все CI-jobs (включая `devtools-agent`) на 3.14.10 | Расхождение dual-support устранено | Отдельного действия не требуется |
| P3 | `pyproject.toml:38,40` | `pyasn1`, `pydantic-core` — прямые deps без импортов в `src`/`scripts` | `pyasn1` закрывает 4 CVE транзитивной зависимости, `pydantic-core` — floor из CVE-волны | Оставить; при обновлении pydantic сверить floor |
| P3 | `Makefile:385-386` | `make clean` делает `compose down -v`, то есть удаляет volumes БД | Имя обещает очистку артефактов, а не данных | Переименовать/guard |
| P3 | `Makefile:243-251,276-284` | mypy-команда продублирована в `typecheck` и `check`; `typecheck-ty` нет в `.PHONY` | Рассинхрон при правке | Зависимость `check: typecheck`; `.PHONY` |
| P3 | `.github/workflows/audit.yml:3-7` | Нет `push: branches: [main]` | Мерж в main не проверяется до weekly cron | Добавить push-gate |

### 3.4. Документация и контекст

| Sev | Файл:строка | Находка | Влияние | Что делать |
|---|---|---|---|---|
| P2 | `docs/arch/src_ui_reflex.md` (1519 строк) vs `src/ui_reflex/AGENTS.md` (204) | Volatile-правила Reflex 0.11 (`state_auto_setters`, `rx.cond(list)`, moment, polling) продублированы | Дрейф при обновлении 0.11.x | В doc — архитектура/причины, правила — только в AGENTS; ссылка |
| P3 | `docs/plans/plan.md` (84 KB) | Закрытые DB-фазы и история drill остаются в единственном плане | План трудно читать; открытые задачи тонут | Сжать закрытые разделы до ссылки на ADR/audit |

## 4. Что проверено и не подтвердилось

- `ChatState._sync` dirty-writes: `_activity_rows`, `_activity_calls`, `_cursor`,
  `_run_id`, `_assistant_index` — приватные поля, `_settable_names` их не
  содержит, Reflex не помечает state. Находка Hy4 снята.
- `setup-uv@v5` включает uv-кеш по умолчанию на GitHub-hosted runners;
  замечание «нет enable-cache» снято, остаются `concurrency` и Playwright-кеш.
- `pyproject`/`uv.lock` используют `--locked` в Docker и CI; зависимости
  воспроизводимы, нижние границы — осознанный upgrade-протокол, а не хаос.
- Clean-architecture contract проходит; единственный импорт `langchain_core` в
  `application/memory/extraction.py` — `TYPE_CHECKING`, не runtime.
- Event-каталог `EventKind` (19 видов) совпадает с `docs/reference/events.md`;
  `db/catalog.toml` (50 таблиц на дату снимка; сверка 2026-12-21 — 39) проходит `db_catalog.py --check`.
- `run_metrics` P1-срез уже закрыт: миграция применена, unit-тесты и полный
  `make check` зелёные (3283 passed, coverage 77.82%).

## 5. Не проверено

- CI-прогоны, Docker build, `reflex compile`, browser/E2E и профилирование —
  не запускались; выводы по CI/Docker статические, с проверкой конфигов.
- Integration `--require-db` не запускался: нет `SISYPHUS_TEST_DATABASE_URL`;
  dev-DSN запрещён контрактом.
- Параллельный workstream в рабочем дереве не аудировался и не трогался.
- Оценки выигрыша (время CI, размер образа, QPS polling) — порядковые, без
  замеров на стенде.
- Сверка среза 2026-12-19 (историческое свидетельство): `pytest tests/unit
  tests/contract` — 5034 passed, 6 skipped + 2 падения вне среза
  (`test_layer_matrix_*`); строка про `mypy` — ошибка исторического среза
  (в проекте type-check — `ty==1.5.0` blocking full-scope); `semantic_noise.py`
  — 0 ошибок; `observability_lint.py` — 0/67/43; integration-наборы только
  `--collect-only` (3 collected); полный `make check`/coverage/DB/E2E не
  запускались.

## 6. Закрыто в S-срезе (2026-12-06)

- `executor.py`: `except GraphBubbleUp: raise` + regression на базовый класс.
- CI: уникальное имя coverage-артефакта, `concurrency`, кеш Playwright;
  `gate` оставлен статикой, unit/contract с покрытием идут только в `coverage`.
- Dockerfile: `chown app:app /app` без `-R`.
- `compose.prod-like.yml`: `restart: unless-stopped` для долгоживущих сервисов,
  `pg_isready`-healthcheck PgBouncer и `service_healthy` в зависимостях.
- UI: удалён мёртвый `_desktop_only`.
- `deployment.md` и `Makefile`: `STAND_WORKERS` по умолчанию `1`, то есть
  два воркера; `2` даёт трёх. `make clean` больше не удаляет volumes, для этого
  есть `clean-volumes`.
- `Makefile`: `typecheck-ty` в `.PHONY`, `check` использует общий `typecheck`.
- Observability: unified `RunTaskHandler` и one-shot `RunWorker.tick()` входят
  в run-scope; `run_id`/`worker_id`/`attempt` есть в спане и логах.
- `transition`: идемпотентный повтор терминального статуса принимается только
  от той же попытки; stale attempt получает `None`. Integration-regression
  добавлен.
- `save_resume_budget`: оставлен осознанно — кодирует merge бюджета с
  решениями, используется in-memory seam и покрыт integration-тестом; при
  появлении production-вызова потребует lease/attempt guard.
- PostgreSQL: partial index `runs_user_running_idx` для count running по
  `user_id`; миграция `242` применена к `sisyphus_dev`.
- `agent_tracing/masking.py`: маскирование спанов вынесено из `tracing.py`
  (975 → ~660 строк), setup-модуль больше не смешивает приватность и lifecycle.
- `persistence/runs`: repository, event store и finalizer разнесены по
  `run_repository_postgres.py`, `run_event_store_postgres.py`,
  `run_finalizer_postgres.py`; `run_store_postgres.py` оставлен как модуль
  констант/хелперов и re-export.
- `list_claimable`: коррелированный `count(*)` заменён одним CTE-агрегатом;
  старый и новый запросы сравнены на синтетических accepted/running строках
  в транзакции с rollback.
- Contract-test `test_module_size.py`: новый модуль вне allowlist не может
  превысить 1000 строк; текущие god-файлы зафиксированы как долг.
- `WorkspaceState`: substates `DocsState`, `GoalsState`, `NotificationsState`,
  `MemoryState`, `McpState`, `LlmSettingsState`, `RunsState`,
  `ResearchTasksState` и `CliTokensState` вынесены в отдельные модули; общие
  principal/locale-helper'ы — в `workspace/support.py`; компоненты разделов
  переведены на новые states.

Осталось: остальные substates `WorkspaceState`, split `assembly`,
предсборка UI-образа для Docker (`make up`/E2E уже на `--prebuilt`).
