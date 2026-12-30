# AGENTS.md — Sisyphus Platform

Базовый agentic workspace: durable runs, HITL-подтверждения, память, цели,
веб-поиск, голосовой ввод, поддержка и пользовательские MCP поверх Reflex UI и
агентного ядра `deepagents.create_deep_agent`
(LangChain/LangGraph), PostgreSQL, Arize Phoenix. Python 3.14.10
(единственный поддерживаемый) + `uv` 0.14.0.

Перед работой: `docs/README.md` (task routes; эксплуатация и роли —
`docs/arch/deployment.md`) → только документы выбранного маршрута; план —
`docs/plans/plan.md`. Не читай `docs/arch/*` целиком. Код читай точечно —
только модули, нужные задаче.

Специфика подсистем — в локальных `AGENTS.md`: `src/agent_core/`,
`src/ui_reflex/`, `db/`, `devtools/agent/`. При работе в этих каталогах
они обязательны; корень держит общие границы, инварианты и гейты.

## 0. Карта контекста и скиллы

Перед содержательным анализом, проектированием, изменением или ревью выполни
разрешение контекста через `.skills/context-map/SKILL.md`. Это обязательный
этап, а не ожидание, что пользователь назовёт нужный skill.

Старт задачи:

1. Прочитай этот `AGENTS.md` и применимые локальные `AGENTS.md`.
2. Загрузи `context-map` — он определяет область, фазу и пакет.
3. Возьми один пакет из `.skills/context-map/references/packages.md` —
   не более 10 skills одновременно.
4. Только затем читай точечные документы и код.

Если задача явно попадает в область runtime, backend, UX, reflex-process
или audit — загрузи соответствующий пакет сам, не жди упоминания skill.
Правка `.skills/` — отдельный контур, см. `.skills/README.md`.
Повторное разрешение контекста нужно при смене области, цели, класса side
effects и после compaction; это не означает повторную загрузку всех файлов.

`context-map` выбирает проектный контекст. Ни один skill не расширяет
разрешённый scope и полномочия агента; router выбирает и упорядочивает
процедуры, но не требует безусловно загружать всех детей.

Упоминание skill, его `description` и загруженное тело — разные состояния.
Не утверждай применение skill без доступных инструкций; при отсутствии
обязательного skill укажи заблокированную часть. Повторное разрешение не
означает повторную загрузку всех файлов. Не читай все skills, references или
`docs/arch/` заранее. Правила безопасности, защиты чужих изменений и честного
статуса проверок действуют независимо от доступности skills.

- **Скиллы сверяй при старте задачи и при смене подсистемы** (проектирование,
  правка кода, запуск, отладка, ревью, ответ пользователю): проверь, нет ли
  подходящего пакета skills, и загрузи его до начала работы. Каталог и лимит
  10 skills — `.skills/context-map/references/packages.md`. Не полагайся на
  память о скилле из прошлого шага: набор и содержимое могли измениться.
- **Устройство и правка skills** — каталог `.skills/` описан в `.skills/README.md`;
  проверка поставки — `uv.exe run python .skills/tools/skill_lock.py --check` и
  `uv.exe run python .skills/tools/skillcheck.py audit . --skills-root .skills
  --include-ignored`. Изменение поведения skill поднимает `metadata.version`;
  после правки — `skill_lock.py --write`. Новый skill не становится активным
  без разрешения и evidence; правка skills идёт отдельным контуром от правки
  task-skill.
- **Промпты и инструкции продуктовых агентов** — skill
  `prompt-and-skill-architect`
  (`.skills/prompt-and-skill-architect/`): проектирование и аудит промптов,
  описаний инструментов, контрактов async-воркеров и pre-action ревьюеров и
  Agent Skills для платформенных агентов
  (`AgentSpec`/`AsyncSubAgentSpec`/`PreActionReviewerSpec`, md-шаблоны промптов,
  `PromptRegistry`, `SkillsMiddleware` в `src/agent_core`) под конкретную модель
  и харнесс; привязка слоёв к этому репозиторию — его
  `references/target-runtime-sisyphus.md`. Скиллы coding-агентов (`.skills/`) и
  границы `AGENTS.md`/`SKILL.md` находятся вне этого скилла.
- **Агентное ядро** — перед ревью и правкой `src/agent_core/**` читай
  Python-дайджест контракта API и частых ошибок фреймворка
  (`.skills/agent-runtime-engineering/references/deep-agents-python-digest.md`),
  полные гайдбуки `deep-agents-*` — адресно по секциям:
  `src/agent_core/AGENTS.md`. Router `agent-runtime-engineering` не отменяет
  это требование.
- **UI на Reflex** — глубокая правка начинается с
  `https://reflex.dev/docs/llms.txt` (+ локальные `reflex-*` скиллы):
  `src/ui_reflex/AGENTS.md`. Router `reflex-engineering` не отменяет это
  требование.
- **Backend-изменения** — пакет `backend`: `platform-postgres-runtime`,
  `platform-db-lifecycle`, `platform-durable-runs`, `platform-hitl`,
  `platform-security-boundaries` + `verify-change`. Runtime-задачи —
  `agent-runtime-engineering` и `deep-agents-*`; промпты, tool-описания,
  контракты async-воркеров, pre-action ревьюеров и Agent Skills платформенных
  агентов — `prompt-and-skill-architect` (пакет `runtime`).
- **SQL и persistence** — `db/AGENTS.md`; destructive-операции и DB-gate
  действуют независимо от выбранного контекста.
- **UX/UI-изменения** — пакет `ux`: сценарий → `platform-ux-spec`;
  компоненты и Reflex → `platform-reflex-ui` (+ `reflex-docs`); независимое
  ревью → `platform-ui-review`; приёмка → `platform-ui-acceptance` +
  browser evidence. Внешние design-craft/browser/quality skills не
  вендорены: Playwright MCP и `docs/reference/agentic_ux.md` покрывают
  evidence, accessibility и performance.

## 0.1. Как запускать команды в этом окружении

Репозиторий лежит на NTFS (`C:\...`), шелл агента — WSL, а `uv`/`make` установлены
под Windows. Каталоги обычно уже в `PATH`, но bash не подставляет `.exe`, поэтому
голые `uv`/`make` не находятся.

```sh
command -v uv.exe            # обычно уже резолвится
uv.exe run ruff check .      # работаем с суффиксом .exe
make.exe check

# только если каталогов нет в PATH:
export PATH="$PATH:/mnt/c/Users/<winuser>/.local/bin:/mnt/c/Program Files (x86)/GnuWin32/bin"
```

- Альтернатива без правки PATH: `cmd.exe /c "make check"` — cwd из WSL
  пробрасывается корректно.
- **Переменные окружения из WSL не доходят до нативных Windows-программ.**
  Префикс `VAR=... uv.exe ...` или `VAR=... git.exe ...` молча игнорируется:
  например, `GIT_INDEX_FILE=.git/index-tmp git.exe add` пишет в основной индекс.
  Передавай через `cmd.exe /c "set VAR=...&& git.exe ..."` или явный env
  дочернего процесса. Для локальных git-операций с временным индексом
  используй WSL-`git` (он читает `GIT_INDEX_FILE`), сетевой git — только
  `git.exe`.
- **Не открывай новые окна терминала/консоли** для `make`, `uv`, серверов и
  фоновых процессов: `CREATE_NEW_CONSOLE`, `start`, `cmd /c start`, `wt` и
  `Start-Process` без `-WindowStyle Hidden` не использовать. Запускай в текущем
  shell или фоновом процессе без окна
  (`subprocess.Popen(..., creationflags=CREATE_NO_WINDOW, stdout=log, stderr=STDOUT)`);
  всплывающее окно мешает владельцу и не считается доказательством запуска.
  `DETACHED_PROCESS` допустим только для процесса, которому не нужна консоль.
- Вложенные кавычки через `cmd.exe /c` ломаются (`python -c "..."`). Для inline-кода
  используй `uv.exe run python -c "..."` или временный `.py`-файл.
- `make.exe` — GNU Make 3.81 (GnuWin32), рецепты выполняются в `cmd.exe`.
- `make.exe typecheck` запускает `ty check src tests scripts devtools/audit devtools/sync`:
  type-check обязателен наравне с `ruff`; отдельного non-blocking обхода и
  baseline нет. `mypy`/`typings/`/`ty-baseline.json` удалены, `devtools/agent`
  проверяется своим strict-`ty` как отдельный проект.
- **Версии библиотек — только факт из `uv.lock`/`.venv`.** Число из памяти
  или из чужого отчёта — гипотеза; в брифы и ревью версия входит вместе с
  командой сверки (например, `grep -A1 'name = "deepagents"' uv.lock`).
- POSIX-инструменты (`sh`, `psql`) живут в WSL-дистро Ubuntu. Default-дистро
  WSL — часто `docker-desktop`: всегда указывай дистро явно
  (`wsl.exe -d Ubuntu ...`, override — `SISYPHUS_WSL_DISTRO`). Release БД с
  Windows-хоста работает через `make.exe db-release` (миграции делегируются в
  WSL, advisory lock остаётся у Python-соединения; детали —
  `docs/arch/deployment.md`). Make-цели с POSIX-скриптами (`db-*`,
  `check-fast`, `db-backup`, `db-restore`) на Windows без `sh` в PATH сами
  выполняются в WSL, а compose внутри WSL — `docker.exe` хоста.
- **POSIX-скрипты в CRLF-дереве.** На NTFS tracked `*.sh` в рабочем дереве
  могут оказаться с CRLF, и WSL `sh` падает на `\r` (`not found`). Не коммить
  CRLF-нормализацию и не переписывай script ради обхода: используй LF-checkout
  (`.gitattributes`) либо на время запуска сними `\r` во временной копии,
  восстанови исходный файл и проверь чистый `git status`.
- **Сетевой `git` — только `git.exe`.** WSL-`git` в этом окружении не умеет
  `fetch`/`push`; локальные `add`/`commit`/`diff` работают и в WSL. Чтение PR,
  issue и CI, а также правка тела PR и запись файлов в ветку идут через
  GitHub MCP; публикация изменений (push) разрешена, остальная запись —
  тело PR, комментарии, review, новые ветки — только после ручного
  подтверждения владельца; merge этим каналом не делается.
- Индекс NTFS часто «шумит» CRLF/stat-кэшем. Перед выводом об изменениях:
  `git update-index --refresh`, затем `git diff --ignore-space-at-eol`; пустой
  вывод = реальных правок нет. Не коммить такой шум и не делай `git add -A`.
- Если вывод Python/тестов искажён (кракозябры вместо кириллицы), проверь
  кодировку: `PYTHONUTF8=1` или `PYTHONIOENCODING=utf-8`; не делай выводов по
  mojibake.
- `docker.exe` (Windows CLI) не читает WSL-пути. Compose override и временные
  файлы для него держи в `C:/...` или в репозитории, а не в `/tmp` WSL.
- Перед полным `make.exe check` / `make.exe test-ui` проверь, что порт 8913
  свободен и нет живого worker/зависших e2e-процессов: иначе прогон может
  занять десятки минут или упасть не по коду. Полный гейт запускай в одиночном
  режиме — параллельный DB-нагрузочный прогон на том же инстансе PostgreSQL
  даёт ложные E2E-падения по таймаутам. Чужие процессы не убивай.
- **Параллельный E2E на той же БД.** Свободного порта 8913 на старте мало:
  другой workstream или соседний проект на том же PostgreSQL может занять порт
  во время сборки фронтенда либо очистить `sisyphus_dev`/E2E-пользователя.
  Перед полным прогоном проверь не только `LISTENING :8913`, но и отсутствие
  чужих процессов `pytest tests/e2e` и `tests.e2e._fake_worker`; при параллельном
  workstream дождись освобождения либо изолируй порт, БД и E2E-пользователя и
  укажи это в отчёте. Чужие процессы не убивай.
- Живой run-worker на той же БД перехватывает E2E-запуски: сценарии без
  fake-ответа падают по таймауту. Останавливай свой worker перед `make.exe
  test-ui` и поднимай после гейта.
- Изменил фронтенд — прогони `make.exe ui-build` (полная prod-сборка + manifest;
  E2E сам пересобирает устаревший manifest) перед `make.exe test-ui`:
  встроенная сборка E2E иногда падает на prerender `/` (`The operation timed
  out`), а прогретая сборка стартует стабильно. Тот же сбой на `check` не влияет.
  `make.exe reflex-compile` — только Python-компиляция, Vite-бандл не собирает.
  Manifest `.web/.sisyphus-ui-build.json` (входы — frontend-файлы/lockfiles/env;
  backend-код, tests и docs сборку не инвалидируют) переиспользуется `make up`
  и E2E; `SISYPHUS_UI_REBUILD=1`/`SISYPHUS_E2E_REBUILD=1` форсируют пересборку.
  Точечный прогон:
  `make.exe test-ui TARGET=tests/e2e/test_reflex_worker_acceptance.py::test_name`
  (или `TARGET="-k ..."`). При падении смотри `.ui_tests/e2e-server.log` и
  `.ui_tests/failures/` (скриншот, URL, console-ошибки).

## 1. Команды

| Задача | Команда |
|---|---|
| Зависимости | `uv.exe sync --locked` (`make.exe deps`) |
| Быстрый гейт | `make.exe check` = `ruff check` + `ruff format --check` + `ty check src tests scripts devtools/audit devtools/sync` + semantic noise + domain trace + observability + policy (`ruff_policy` + `module_size.py --check`) + `pytest tests/unit tests/contract` + coverage 75% + coverage floors (без БД и браузера) |
| Полный гейт | `make.exe check-all` = `check` → `check-db` → `test-ui`; перед пушем обязателен |
| Семантический шум | `uv.exe run python scripts/quality/semantic_noise.py [пути]` (правила — раздел 10) |
| Политика подавлений и размера | `make.exe policy-check` (`scripts/quality/ruff_policy.py`, `scripts/quality/module_size.py --check`; порог 1000 строк, `MONOLITHS` пуст — `docs/arch/module_size.md`) |
| Coverage | `make.exe coverage` |
| Один тест | `uv.exe run pytest tests/unit/test_x.py::test_y -q` |
| Быстрый контур без браузера | `uv.exe run pytest tests/unit tests/contract` |
| UI-приёмка | `make.exe test-ui` (изолированная E2E-БД: `SISYPHUS_E2E_DATABASE_URL` или `SISYPHUS_E2E_ADMIN_URL` в окружении; первый раз `make.exe playwright-install`); точечно — `make.exe test-ui TARGET=tests/e2e/test_x.py::test_y` (или `TARGET="-k expr"`) |
| Запуск UI | `make.exe reflex-run` → :8913 (worker-режим) |
| UI с телефона | `make.exe lan-run` → `0.0.0.0:8913` + LAN-origin; только dev-стенд |
| Durable worker | `make.exe worker` (UI всегда принимает, worker исполняет) |
| Унифицированный worker | `make.exe task-worker` (`SISYPHUS_UNIFIED_TASK_WORKER`): run и куратор памяти (curation-loop) в одном процессе |
| Memory worker | `make.exe memory-worker` (куратор файловой памяти, opt-in, свой advisory lock) |
| Компиляция UI (Python) | `make.exe reflex-compile` (Vite-бандл не собирает) |
| Сборка UI (prod + manifest) | `make.exe ui-build` (`.web/.sisyphus-ui-build.json`; `SISYPHUS_UI_REBUILD=1` — force) |
| Весь стек (хост) | `make.exe up` = postgres + phoenix + s3 + worker + memory-worker + UI (Ctrl+C — стоп; логи в `logs/`) |
| Весь стек (Docker) | `make.exe stand` = сборка образов + s3 + phoenix + PostgreSQL + UI + workers → `https://localhost:8443`; `stand-build`/`stand-down`/`stand-logs`/`stand-status`; `STAND_WORKERS=1` для слабого хоста |
| Сборка Docker-образов | `make.exe build` — собрать прикладные образы prod-like контура (`migrate`, `ui`, `worker`, `memory-worker`) без запуска стенда |
| Проверка compose | `docker compose -f compose.prod-like.yml config` (без запуска) |
| Нагрузка prod-like | `compose.loadtest.yml` + `scripts/load/load_executor.py` / `scripts/load/load_stand.py` |
| DB-gate релиза | `make.exe check-db` или `pytest tests/integration --require-db` (skip = fail) |
| Полный dev | `make.exe dev` = env + deps + db-setup + Reflex UI (worker — отдельным терминалом) |
| БД | `make.exe db-up`, `db-setup`, `db-release`, `db-backup`, `db-restore FILE=`, `db-status`, `db-verify` |
| Аудит проекта | `make.exe audit` = deps + deps-all + OSV + SBOM; по видам: `audit-deps`, `audit-osv`, `audit-sbom`, `audit-perf`, `audit-mutation`; артефакты в `logs/devtools/audit/` |
| Dev-toolkit | `make.exe agent-doctor` / `agent-check` / `agent-diagnose RUN_ID=<id>`; MCP и подключение клиентов — `devtools/agent/AGENTS.md` |
| Синк Sisyphus | `make.exe sync-status/plan/snapshot/briefs/verify/record/mirror/db-check/gates`; пакет `devtools/sync`, правила — `sync_rules.toml`, состояние — `sync_state.toml`, документ — `docs/arch/devtools_sync.md` |
| Phoenix | `make.exe phoenix-up` → :6006; хранилище — SQLite в своём volume, не БД приложения |

- `make.exe check` — контур без БД и браузера: `coverage` внутри вызывает
  `pytest tests/unit tests/contract`, `tests/e2e` он не собирает, Chromium и
  PostgreSQL не нужны.
- E2E-стек пишет логи и артефакты падений в `.ui_tests/` (`e2e-server.log`,
  `e2e-worker.log`, `failures/<nodeid>/`), а session-lock `.ui_tests/e2e.lock`
  не даёт двум прогонам делить порт 8913 и БД; `make.exe up`/`dev_stack.py`
  по-прежнему пишут логи в `logs/`. Чужой слушатель порта не убивается: занятый
  порт или живой lock дают понятный skip/отказ.
- Dotenv стенда живёт в `environment/`: `make.exe env` создаёт
  `environment/.env.local` из `.env.local.sample` без перезаписи,
  `make.exe env-prod` проверяет наличие `environment/.env.prod`. Личные файлы в
  git не хранятся; корневой `.env` читается только как legacy с `WARNING`. Новые
  переменные документируй в `environment/.env.local.sample` и `config/*.toml`.
- Всё запускай через `uv`, а не системным Python.
- Раскладка CLI-скриптов — `scripts/README.md`: группы `db/`, `ops/`, `load/`,
  `quality/`, `dev/`. Новый скрипт идёт в группу; в корне `scripts/` остаются
  только `__init__.py`, `_errors.py` и bootstrap корня `_bootstrap.py`
  (`pyproject.toml` + `REPO_ROOT`); общие примитивы quality-скриптов
  (`Finding`, исключения, `LAYER_MATRIX`) — `scripts/quality/_common.py`.
- Меняешь `pyproject.toml` — обнови `uv.exe lock`; `uv.exe sync --locked` намеренно
  падает, если lock-файл устарел.
- **Смена digest базового образа или донора в `Dockerfile`:** после обновления
  digest обязателен фактический `make.exe build` до push, а путь к бинарникам
  донора дополнительно фиксируется контрактным тестом; `make.exe check` образы
  не собирает, поэтому битый `COPY --from` иначе остаётся незамеченным.

## 2. Слои и границы

```text
src/domain/          # сущности, value objects, доменные ошибки, порты; 0 фреймворков
src/application/     # DTO, порты, use cases; только domain + абстракции
src/agent_core/      # deepagents: models, harness, agents (+middlewares), mcp, registry, prompts, persistence, agent_tracing, state_projection
src/infrastructure/  # config, logging, masking, http, llm, search, mail, parsers, mcp, persistence, agent_runtime, export, security
src/bootstrap/       # composition root: AppContainer, сборка адаптеров и use cases
src/ui_reflex/       # тонкий Reflex-адаптер: state, components, projection, run/loop
```

- Импорты только абсолютные `src.*`; относительные запрещены ruff.
- `domain` не импортирует langchain/langgraph/deepagents/sqlalchemy/asyncpg/
  psycopg/httpx/phoenix; `application` — не импортирует `ui_reflex`/
  `infrastructure`. Внешний UI-фреймворк не должен протекать в эти слои. Это проверяют
  `tests/contract/test_clean_architecture_contracts.py`
  и `tests/unit/domain/` — нарушение валит гейт.
- Зависимости собираются только в `src/bootstrap/container.py`; UI вызывает
  use cases, а не репозитории. `AppContainer` типизирован прикладными
  портами/фасадами: поле, доступное UI, обязано иметь тип из `src.application`
  (проверка по аннотациям, без `Any`, адаптеров и доменных портов);
  `api_app`/`auth_app` строятся лениво; голосовой ввод идёт через
  `SpeechTranscriptionService`/`SpeechTranscriptionPort`, а UI не читает
  инфраструктурный `SpeechConfig`.
- Канонический ACI-envelope инструментов — `application/shared/envelope.py`
  (`ENVELOPE_KEYS`, `ERROR_ENVELOPE_KEYS` с `message` только у отказа,
  `build_envelope`). Им собирают ответ `bootstrap/tools/tool_envelope.py` и
  `shared/operations.py::operation_error`; `agent_core/mcp/tools.py` повторяет ту
  же форму в строковом протоколе, потому что `agent_core` не импортирует
  `application` (контракт — `tests/contract/test_tool_envelope_contract.py`).
- Каталог подписей i18n ставит точка входа через
  `src/infrastructure/config/i18n_files.install_catalog_files` до первого
  `resolve`; файлового I/O и `tomllib` в `src/application` нет (контракт
  `tests/contract/test_application_no_file_io.py`).
- Новый модуль `src/**/*.py` — не длиннее 1000 строк; распил монолита сохраняет
  публичный фасад и паттерн (`component-sections`, `state-facade`,
  `projection-reducer`, `repository-slices` — `docs/arch/module_size.md`);
  нарушение валит `make.exe check` и CI `gate`. Временный долг живёт только в
  `MONOLITHS` с потолком, сейчас список пуст.
- Три уровня настроек не путать: `AgentSpec` (продуктовый режим, `config/agents.toml`),
  `ProviderProfile` (подключение LLM, `config/llm.toml`), `HarnessProfile`
  (поведение рантайма под семейство моделей, `config/harness.toml`).
- Встроенные middleware `deepagents` заменяются по `.name` в `middleware=`.
- Контекст запуска, попыток инструментов и логов восстанавливается
  previous-value через `set`, а не `ContextVar.reset(token)`: async-генератор
  исполнителя продвигается из разных задач, и токен принадлежит чужому
  `Context`. `reset(token)` допустим только в одном контексте без смены задачи.
- **Аннотации, которые фреймворк резолвит в рантайме** (обработчики Reflex и
  upload, pydantic-модели), не могут ссылаться на имена из
  `if TYPE_CHECKING:`: в рантайме их нет, `get_type_hints()` возвращает `{}`
  или бросает `NameError`, и сценарий ломается — upload отвечает 500, событие
  теряет параметры. Импортируй такие имена на уровне модуля; проверка —
  `tests/contract/test_runtime_annotations.py`.
- **Терминальный клиент — второй тонкий удалённый клиент, не второй backend**
  (реализовано). CLI/TUI не подключается к PostgreSQL, не импортирует
  `AppContainer`, не строит граф Deep Agents и не читает checkpoints;
  поставляется отдельным репозиторием `sisyphus-cli`
  (https://github.com/alehsahitau/sisyphus-cli) со своим
  `pyproject.toml`/`uv.lock` и гейтом, без зависимостей от кода этого
  репозитория: клиент потребляет серверные view-модели
  (`GET /api/v1/conversations/{id}/view`, `GET /api/v1/capabilities`)
  и отказывает при расхождении версий протокола. HTTP API — второй входной адаптер в том же UI-процессе
  (Starlette через `api_transformer`, как `auth_app`): наружу — только
  сериализованные DTO и container-surface (`*_use_case`/`*_query`/
  `*_service`) под тем же contract-тестом поверхности, что и UI; `user_id` —
  только из проверенного principal (cookie-сессия или отзываемый
  CLI-токен с хэшем at rest). Журнал `app.run_events` — транспорт исполнения
  run, а не поток синхронизации клиентов: диалоговые изменения (новые
  сообщения, run, решения) читаются композитным state-запросом; `interrupted` —
  только подтверждённый сервером исход, потеря связи — отдельный
  connection-статус. Отсутствие пользовательского credential на resume не
  подменяется тихо серверным профилем: имена требуемых ключей — несекретные
  метаданные запуска, видимые клиенту.

## 3. Инварианты

- Владение запуском — пара `(worker_id, attempt)`: запись события, heartbeat и
  финал проверяют обе части, поэтому протухшая попытка не дописывает журнал
  после перехвата. Один run-worker исполняет до `max_concurrent_runs` запусков;
  второй разрешается `SISYPHUS_WORKER_ALLOW_MULTIPLE=true`, memory-worker
  (куратор памяти) всегда один (свой lock). Один пользователь держит до 5
  `running`; следующие запуски остаются `accepted` («подготовка»), `max_pending`
  не ограничен.
- Принятие запуска и его immutable input — одна транзакция: повтор
  `idempotency_key` возвращает существующий вход; тот же ключ с другим
  `command_fingerprint` — `IdempotencyConflictError` (409), а не молчаливый
  возврат чужого запуска.
- Подтверждаемые данные меняются только через approval use case из durable
  proposal (`approve`/`reject`): проверка владельца + optimistic locking по
  версии; `reject` данные не мутирует. Необязательный `comment` — причина
  отклонения (≤ `MAX_DECISION_COMMENT_CHARS`) — хранится в `app.decisions`,
  доходит до модели как `reject.message`; worker строго проверяет
  `resume_payload` (`failed(runtime_contract)` до исполнителя). Поле
  `edited_after_text` остаётся в DTO/схеме 354, но платформенные виды
  (`mcp_tool`, `support_issue`) его не принимают; UI-формы правки текста нет.
  История решений и квитанции читаются owner-scoped
  (`ListDecisionHistoryQuery`/`GetProposalDecisionsQuery`), комментарий и текст
  правки не попадают в `approval.resolved` и share.
- Подтверждаемые изменения и любые side effects — только после подтверждения;
  суммаризация чата не имеет права менять пользовательские данные.
- HITL в графе — через `interrupt()`/`HumanInTheLoopMiddleware`: до `interrupt()`
  никаких неидемпотентных мутаций; не перехватывай `GraphBubbleUp` широким `except`.
- Клиентский ввод (`command`, `proposal_id`, `conversation_id`) недоверенный:
  выбор агента только через `ResolveAgentSelectionUseCase`
  (command → modes → session → profile → default) с серверным ACL.
- Ссылка на разговор — read-only capability: в БД только SHA-256 токена, срез
  заморожен по `snapshot_seq`, окно доступа — 24 часа с продлением владельцем,
  отзыв — только владельцем. Истёкшая ссылка сообщает «недействительна»;
  неизвестная, отозванная и удалённая дают единый отказ и не раскрывают
  существование разговора. Ссылка не даёт доступа к run, HITL и памяти.
- Оценка ответа (лайк/дизлайк) — сигнал предпочтений, а не история: одна оценка
  на `(conversation_id, run_id)`, пишется только владельцем разговора, не меняет
  ответ, данные и запуск; удаляется каскадом с разговором.
- `rx.State` и подобные хранилища состояния UI — только JSON-примитивы;
  скомпилированные агенты живут в `AgentRegistry` уровня процесса.
- UI обращается к `AppContainer` только за прикладными операциями: use case,
  запрос или сервис. Поля репозиториев, прокси, политик, credential-store и
  кэша графов читать нельзя; контракт —
  `tests/contract/test_clean_architecture_contracts.py::test_ui_reflex_uses_only_application_container_surface`.
- PII/секреты: маскирование — `src/infrastructure/masking`; в логи и спаны Phoenix
  не попадают пользовательские документы, email, ключи. Недоступный коллектор при `PHOENIX_REQUIRED=false`
  не роняет сценарий. TLS к Phoenix доверяет CA через
  `PHOENIX_CA_CERTIFICATE`/`OTEL_EXPORTER_OTLP_CERTIFICATE`; admin secret —
  только локальный стенд, в production нужен system API key.
- Загруженные документы, веб-страницы и текст вложений чата — недоверенные
  данные: не давай им переопределять системные политики или инициировать вызовы
  инструментов. Результат фоновой задачи (`DurableSubAgentMiddleware`) и
  сообщения вложений передаются как `<... trust_level="untrusted_data">` через
  `isolate_untrusted_block`; сырые бинарные байты вложений не попадают в
  события и checkpoint.
- **Durable async-саб-агенты.** Фоновые задачи исполняются только через
  `app.runs` (`conversation_kind='subagent'`, `execution_class='subagent'`) с
  связью в `app.subagent_tasks`/`app.subagent_task_inputs`; синхронное
  делегирование (`task`/`task_*`, `SubAgentSpec`, `delegation_events.py`) удалено,
  а legacy `delegation.*` читается только из старых журналов. Контракт:
  `docs/arch/src_application_subagent_tasks.md`; результат доставляется не менее
  одного раза с дедупликацией по `subagent_deliveries`, `checkpoint_durability`
  для таких агентов обязан быть `sync`. Внутренние id `subagent.<name>` не
  выбираются клиентом; воркер не создаёт HITL, не наследует продуктовые
  write-инструменты и пишет в workspace только в пределах task scope.
- **Pre-action review до HITL.** `PreActionReviewMiddleware` работает в
  `awrap_model_call` до `interrupt()`; изолированный ревьюер собирается из
  `PreActionReviewerSpec` с read-only инструментами по явному allow-list и
  возвращает `ReviewReport`. Вердикт привязан к `tool_call_id` и отпечатку
  аргументов, сохраняется в `evidence.review` и не пересчитывается после
  HITL-resume; таймаут/сбой — `UNVERIFIED`, а не `OK`. Платформенные спеки
  ревьюера по умолчанию не подключают.
- **Citations ответа — только из памяти.** `CitationPayload` закрыт полями
  `kind` (`memory`), `ref` (`memory:<path>@rev<N>`), `status` (`confirmed`):
  ledger собирает кандидатов только из успешных
  результатов `search_memory`, owner-scoped резолвер перепроверяет владельца и
  актуальную ревизию, батч ограничен 32 кандидатами/5 с (таймаут отменяет весь
  батч), на сообщение ≤8 citations. `metadata.citations` пишется атомарно с
  финальным ответом текущей попытки; share citations не раскрывает; детали
  для Evidence Drawer — `GET /api/v1/citations/detail` (owner-scoped,
  `no-store`, чужой источник — `200 unavailable`).
- **Переписывание последней реплики** (`StartForkedTurnCommand.rewrite_last`)
  создаёт новую ветку с контекстом до переписываемой реплики и не меняет
  исходный разговор; цель проверяется под transaction-level advisory-lock
  разговора (`rewrite_not_last`/`rewrite_ambiguous`/`rewrite_stale_target`/
  `rewrite_unchanged`, `BusyError` для активного запуска). Черновики поля ввода
  живут по разговорам в состоянии сессии.
- **Сетевая безопасность пользовательских LLM.** `build_user_chat_model`
  использует guarded sync/async HTTP-транспорты (`follow_redirects=False`,
  `trust_env=False`), проверяющие схему/хост/DNS на каждом запросе;
  `probe_user_provider` трактует 3xx как отказ. `allow_private=True` разрешает
  только private/loopback, а metadata/link-local запрещены всегда. Секреты
  Vault — не короче 12 символов, redactor использует тот же порог, `display_hint`
  показывает 2+2 только для значений ≥16. Голосовой `/api/transcribe` имеет
  admission gate (1 слот, быстрый `429` до чтения тела).
- **Общий формат документа — в домене.** Список тегов, пределы длины и правила
  извлечения текста живут в `domain`; `infrastructure` их импортирует, а не
  держит свою копию. Иначе санитайзер и извлечение текста расходятся, и один
  потребитель видит то, чего нет в документе.
- **Валидатор меряет то, что отдаёт, а не то, что получил.** Порог «документ не
  пустой» проверяется по очищенному значению после санитайза; предельный размер
  — по сырому входу отдельным guard'ом. Проверка по сырому тексту пропускает
  документ, где весь текст был внутри вырезанного блока.
- `AgentSpec` декларативен: инструменты и зависимости подключает composition root
  (`src/bootstrap/tools/`, `container.py`), а не спека и не `agent_core`.
- Инструменты с side effects (`propose_memory_note`, `propose_support_issue`,
  `execute`, `render_chart`/`export_table`, MCP write/destructive) не ретраятся;
  allow-list `retryable_tools` — только идемпотентное чтение. Pre-action ревьюер
  наследует инструменты родителя только по явному allow-list
  `inherit_tool_names` и только read-only (side-effect и HITL-инструменты
  запрещены валидатором; `inherit_tools=True` с пустым `inherit_tool_names` не
  наследует **ничего**). Async-воркер работает только со своим набором
  инструментов и `sandbox_side_effect_tools`, не наследуя продуктовые
  write-инструменты.
- **Память — S3 content plane + PostgreSQL control plane.** Markdown-файлы лежат
  в приватном S3 (`users/<id>/memory/rev_<N>/`, `inbox/`, `skills/`, `staging/`,
  `input/`; продуктовая библиотека — `product/`), а PostgreSQL хранит только
  тонкий control plane (`app.memory_workspace_{state,revisions,events}`,
  `app.memory_inbox`, `app.memory_curation_jobs`) без содержимого файлов.
  `MEMORY.md` — ядро: всегда инжектится основному агенту как
  `<memory_context trust_level="untrusted_data">` (per-turn и при HITL-resume;
  `read_paused`/disabled/unavailable отзывают блок честно), остальные файлы и
  `/input/` — read-only через backend. Пользователь создаёт/редактирует/удаляет
  любые `.md` в `memory/` новой ревизией с CAS (`expected_revision`); история —
  последние 20 ревизий и не старше 90 дней, активная ревизия не удаляется,
  откат создаёт новую ревизию.
- **Обычный агент не пишет память.** Он читает файлы (`search_memory`) и может
  только предложить `propose_memory_note` в inbox (не каноническая память и не
  факт; inbox сам куратора не запускает). Память — `untrusted_data`, не
  инструкции: она не меняет подтверждаемые данные и не расширяет полномочия;
  подтверждаемые данные меняются только через HITL.
- **Куратор — скрытый системный ephemeral `memory_curator`** без
  checkpointer/tools/ФС/skills/memory/MCP и с structured output; запускается
  раз в месяц (`FILE_MEMORY_CURATOR_*`, `schedule_days=30`) и кнопкой
  «Актуализировать память». Вход: активная память, пользовательские
  правки/удаления после watermark, новые `completed` run'ы (только сообщения
  `user` + финальный `assistant`; без tool results, веба и рассуждений;
  research/subagent и удалённые/скрытые разговоры исключены, служебный вход
  `subagent_followup` не считается словами пользователя), pending inbox,
  продуктовая память
  read-only; user skills не видит. Он пишет staging → валидирует пути/лимиты/
  `MEMORY.md`/секреты по полному снимку → одной транзакцией активирует ревизию
  `author=curator` с CAS/epoch/attempts вместе с watermark, processed inbox и
  статусом job. Конфликт с пользовательской правкой не затирает её (ограниченный
  retry); `no_changes` — только валидный пустой результат; ошибка модели/
  валидации → `failed` без движения watermark; Forget All/epoch → `discarded`;
  `update_paused` → defer. `memory.updated` (`artifact_type=memory_revision`,
  `artifact_id=revision_id`) публикуется идемпотентно только после commit.
- **Скрытые системные спеки.** `skill_curator` — ephemeral/system-only куратор
  пользовательских скиллов без
  tools/ФС/skills/memory/async_subagents/pre_action_review;
  `speculative_fork_assistant` — system-only read-only спека спекулятивных
  веток без side-effect/HITL/MCP, пользовательских скиллов, async-воркеров и
  pre-action review. Обе не входят в UI-каталог и доступны только системному
  сценарию.
- **Пользовательские правки и удаления — закон:** куратор их не откатывает и не
  восстанавливает удалённое без нового явного упоминания. `read_paused` скрывает
  память только от агента (файлы/история/куратор остаются); `update_paused`
  блокирует только cron/кнопку куратора, ручные правки разрешены. Forget All
  увеличивает `memory_epoch`, сбрасывает active/watermark и очищает
  memory/inbox/staging в PG и S3 (skills/input не трогает); старые run'ы память
  не восстанавливают. Удаление аккаунта чистит весь `users/<id>/` и legacy
  `documents/<id>/` best-effort.
- **Пользовательские скиллы** — форма (название, что делает, когда/когда не,
  шаги, границы, проверка) → сервер собирает `SKILL.md` (frontmatter только
  `name`+`description`, без scripts/metadata); CRUD только пользователь;
  `/skills/user/` read-only; доступны `assistant`, его pre-action ревьюеру и
  async-воркерам (не support/research/curator); изменения со следующего
  запуска; slug/reserved продуктовые имена/лимиты/`expected_revision`
  (SHA-256; S3 не даёт CAS — проверка до записи).
- **Продуктовая память** — `src/agent_core/memory/library/{PRODUCT,MEMORY_AND_EVIDENCE}.md`
  (два файла без frontmatter) через `load_product_memory_core()` (ядро ≤1200,
  файлы ≤8000), синк в `product/` — `scripts/ops/product_memory_sync.py`; ядро в
  system prompt как `<product_memory trust_level="reference_data">` и маршрут
  `/product-memory/` read-only; обновление только через репозиторий/релиз,
  runtime-писателей нет, секретов/PII нет.
- **Storage/TTL:** один приватный бакет; ключи — по `src/domain/user_storage.py`
  (`users/<id>/input/<doc_id>` — исходные байты; срок 3 дня объявлен в
  `StorageConfig.ttl_days`, bucket-wide `Expiration` запрещён: `storage_init`/
  `--check` падает при правиле, покрывающем `users/` или `product/`).
  Автоматический application sweeper для `users/<id>/input/` пока не реализован
  (открытый долг в `docs/plans/plan.md`); приложение удаляет объекты при
  удалении аккаунта (весь префикс `users/<id>/`) и явном удалении объекта.
  Память, skills и inbox живут под своими префиксами. Ключи и логи не содержат
  PII/контента сверх `user_id`/revision/UUID;
  S3 приватный, TLS в production; ownership A/B по `user_id` из principal — на
  всех операциях памяти/skills/inbox/куратора.
- **`FILE_MEMORY_ENABLED` (дефолт `false`) — честный disabled:** без него
  сервисы памяти/куратор/skills не собираются, маршруты `/memory/`,
  `/input/`, `/skills/user/` и продуктовая память не монтируются, UI показывает
  выключенное состояние. Инструменты `search_memory`/`propose_memory_note`
  остаются в наборе агента и возвращают `degraded`/`disabled` envelope (а не
  утверждают, что данных нет). `memory-worker` обслуживает куратора
  (curation-loop, memory-lock 22), unified `task-worker` запускает run +
  curation-loop под тем же lock (single instance); старые Memory v1
  классы/таблицы удалены, данные не мигрируются.
- Пользовательский MCP: только HTTPS, stdio запрещён, инструмент активен после
  подтверждения, права проверяются перед каждым вызовом; write/destructive идут
  через HITL. Ключ не хранится как настройка: только private-state сессии и
  кратковременный `app.run_inputs.secrets` (очищается после claim); в логи и
  чекпоинт не попадает. Каталог пользовательских MCP-инструментов и discovery
  кэшируются на короткий TTL (5 с); локальная мутация сбрасывает снимок сразу,
  сбой/смена схемы/ключа сбрасывает discovery, сырой токен в ключ и логи не
  попадает. `allow_data_egress` — декларация, не технический контроль.
- **Внутренний MCP-шлюз и deferred-инструменты.** Доменные инструменты
  продуктовых агентов (`assistant`, `research_assistant`, `support_assistant`)
  доставляет `InternalMCPGateway` in-process: без сокетов, портов, HTTP,
  subprocess и записи сервера в `config/mcp.toml`; канонические имена без
  префикса `mcp__`, скрытый `RunnableConfig`, JSON-envelope верхнего уровня,
  metadata `{'mcp': {'server': 'sisyphus', 'internal': True}}`. Scope агента
  фиксируется сборкой и проверяется на каждом вызове; скрытие схемы — не
  авторизация, HITL и policy сохраняются. Обёртки `assistant` помечаются
  `defer_loading`: схемы скрыты до чтения скилла (его `metadata.include_tools`)
  или `tool_search`; `DeferredToolGateMiddleware` отклоняет вызов скрытого
  инструмента, а в сертифицированной provider-native ветке пропускает только
  при активном `native_tool_search` фактической модели (metadata/config его не
  переопределяют). `ToolSearchMiddleware`/гибрид ставится при наличии
  deferred-обёрток даже при `MCP_TOOL_SEARCH_ENABLED=false`; внешние MCP
  остаются под `MCPConfig`. Явный `required_tools` (включая пустой кортеж)
  не перезаписывается глобальным `TOOL_CRITICALITY`.
- **LoopGuard и бюджеты.** `LoopGuardMiddleware` считает накопительно за запуск
  точные вызовы `(agent_scope, thread_id, run_id, tool, sha256(args))` и
  блокирует десятый одинаковый вызов (`loop_guard_threshold=10`); первая
  блокировка восстановима (run не деградирует, инструменты остаются), вторая в
  том же scope даёт `degraded(stuck_loop)` и synthesis без tools; side-effect
  инструменты guard не блокирует. Дефолты — `model_call_limit=100`,
  `tool_call_limit=200`; у ревьюера `model_call_limit=15`, `tool_call_limit=10`,
  у async-воркеров — `30/25`.
- Удаление аккаунта — только владельцем; экспорт хранит метаданные, не файл.
- Браузерный рендер страниц — только чтение (навигация и текст), без кликов и
  ввода; тот же SSRF-гард проверяет каждый запрос, контекст одноразовый и без
  cookies. Эвристики закрытия страниц нельзя выдавать за подтверждённый факт.
- **Голосовой ввод распознаётся локально и не хранится.** Аудио живёт в памяти
  одного запроса `/api/transcribe`; в БД, S3 и чекпоинт оно не попадает, а
  провайдер STT — `faster-whisper` на CPU (`SpeechConfig`), не внешний
  сервис. Маршрут требует серверную сессию и `X-Sisyphus-CSRF`; пределы размера
  и длительности проверяются до инференса, тишина отвечает `empty_transcript`,
  а не пустой строкой. Текст ставится в поле ввода и уходит агенту только после
  отправки пользователем: ошибка распознавания не должна быть необратимой.
- Модель STT грузится лениво и один раз на процесс; ошибка загрузки кэшируется,
  иначе каждый запрос заново скачивал бы веса. Инференс блокирует поток, поэтому
  маршрут уводит его в рабочий поток, а не в event loop.
- **PyAV закреплён `<19`** рядом с `faster-whisper`: `av 19.0.0` убрал
  `metadata_errors` из `av.open`, и декодирование записи падает на `TypeError`;
  17.x/18.x аргумент сохраняют.
- `degraded` — терминальный и честный статус: лимит вызовов, мягкий бюджет или
  `unknown_outcome` write-инструмента не должны превращаться в `completed`.
  Не «улучшай» статус в рендере и не глотай причину.
- Терминальный статус и финальный ответ фиксируются одной транзакцией. При сбое
  записи истории — один повтор, затем `degraded(history_write_failed)` без
  `final_reply` в этой транзакции; ответ остаётся в `app.run_events`, история
  повторяется best-effort. Не подменяй сбой на `interrupted(lease_expired)` и не
  ставь `completed` без восстановимой истории. Куратор памяти читает только
  завершённые `completed` run'ы (без `research`/`subagent`, скрытых и удалённых
  разговоров), а не `degraded`/`failed`/`cancelled`.
- Память о запуске (`app.run_inputs` с `prompt`/`secret_refs`) сохраняется при
  `checkpoint_resume` и удаляется на терминале; составной прогресс контекста
  (`run.terminal.context`, включая паузу HITL) не смешивается с суммарным
  `usage`. Ручное сжатие `/compact [focus]` разбирается только на новом ходе,
  `focus` не попадает в логи/события, а сбои сжатия не ломают ход. MCP
  pass-by-reference хранит большие read-only результаты только в process-local
  `MCPResultStore` с TTL/лимитами и fail-closed вне активного run.
- Ошибки инструментов делятся на терминальные (валидация, права, отсутствие файла)
  и транзиентные (сеть, таймауты). Терминальные уходят в `ToolErrorMiddleware`, а не
  в бесконечный retry.
- Контракт UI — только `EventEnvelope` (`application/events.py`): `seq` возрастает,
  `event_id` уникален, `payload` без объектов рантайма. Каталог событий, payload,
  producer/consumer и признак `implemented`/`reserved` —
  `docs/reference/events.md`; расширение каталога — только вперёд, без
  переименований и удалений.
- Режим исполнения (`inprocess`/`worker`) един для инсталляции: не смешивай их на
  одной БД, иначе worker при reconcile вернёт чужие `running` в очередь на
  checkpoint-resume или пометит их `interrupted`.
- **Порты запусков и очередь.** Heartbeat-тик читает lease/tombstone/cancel/steer
  одним `heartbeat_status` (`UPDATE ... RETURNING`); фоновые проходы батчевые
  (`get_many`, `expire_pending_many`, `list_run_ids_with_pending`) с fallback для
  узких двойников. Redaction текста `app.run_messages` — единый SQL
  `infrastructure/persistence/runs/message_redaction.py`; метрики
  `app.run_metrics` — общий `run_metrics_sql.py`. На паузе `finalize` сливает
  `resume_payload.budget` с существующими решениями в той же транзакции;
  отдельного `save_resume_budget` нет. Замеры checkpoint/claim/finalize пишутся в
  `app.run_metrics` (миграции `271`–`272`).
- **Браузерный рендер** идёт на выделенном browser loop в отдельном потоке
  (Proactor на Windows, selector на остальных платформах), чтобы selector-loop
  приложения с async `psycopg` не лишал Playwright subprocess-транспорта; Uvicorn
  на Windows использует `RecoveringSelectorEventLoop` с восстановлением
  self-pipe. Синхронная reportlab-раскладка уходит в `asyncio.to_thread`.
- `run_id` — серверный идентификатор, не `client_token`; `user_id` — из principal,
  не из payload клиента. MCP-серверы и инструменты — пользовательские данные,
  их выбор проверяется по владельцу в БД, а не по имени из запроса.

## 3a. Наблюдаемость

Уровень лога выбирается по влиянию на сценарий, а не по месту в коде:

- `DEBUG` — всё для точечной отладки: вход/выход, параметры без PII, ветки,
  `rowcount`, длительности. В `prod` он скрыт, поэтому операционно важное
  событие не должно существовать только на `DEBUG`.
- `INFO` — только ключевые бизнес-события: вход/выход пользователя, приём и
  финал запуска, HITL-решение, старт/стоп сервиса, удаление данных.
- `WARNING` — ожидаемый отказ без ошибки: ACL/CSRF, истёкшая сессия, мягкий
  лимит, retry, пустой результат, чужой advisory lock.
- `ERROR` — ошибка, после которой happy-path не потерян: fallback/деградация
  сработала, операция пользователя провалилась, процесс жив.
- `FATAL` — сценарий нельзя продолжить: приложение не стартует, запуск нельзя
  финализировать, недоступен обязательный коллектор, нарушена privacy-граница.

Правила:

- Одно событие пишет один слой. Store и UI добавляют технические поля
  (`rowcount`, `duration_ms`), бизнес-уровень ставится на границе, где известен
  `user_id`.
- Обязательные поля: `run_id`, `conversation_id`, `user_id`, `worker_id`,
  `attempt`, `code`, `count`, `duration_ms`, `error_type`. Для исключений —
  `exc_info=True`, если нужен стек.
- PII и секреты не попадают в `msg` и `extra` даже при включённом маскировании:
  маскирование — последний барьер, а не разрешение логировать пользовательские
  документы, токены, email и тексты сообщений.
- Отказ без лога допустим только с явным `noqa` и причиной. Новый лог на
  ключевом пути сопровождается regression-тестом на уровень и событие.
- **Старт процесса не зависит от внешних сервисов, кроме обязательной
  инфраструктуры.** Entrypoint (worker/task-worker/memory-worker/UI) завершается
  с ненулевым кодом только когда процесс нельзя продолжить (недоступна
  PostgreSQL, нарушена privacy-граница). Недоступный LLM-провайдер, отсутствующая
  модель, внешний API или screening-бэкенд — это `WARNING` с причиной при старте
  и честная деградация конкретного run/job (`failed`/`degraded` с причиной в
  UI), а не остановка стека. Новые entrypoints следуют тому же правилу.
- Каталог наблюдаемости и приоритеты — `docs/audit/2026_12_observability_audit.md`;
  статус исправлений — `docs/audit/observability_remediation.md`.
  `AcceptTurnUseCase` обёрнут в `trace_context` (`phase='accept'`), accept-логи
  идут в `log_context`; auth-маршруты привязывают `log_context` для
  login/register/logout/transcribe; `prompt_trace_context` на live-пути пишет
  `prompt.name`/`prompt.version` в спан и `prompt_name`/`prompt_version` в
  `log_context`; `/readyz` проверяет worker-контур (lock, lease, очередь) и
  возвращает 503, если он недоступен.
- Проверка политики: `uv run python scripts/quality/observability_lint.py`:
  L1 (error) — `FATAL` вне разрешённых файлов; L2 (warning) — `except` без лога
  и `noqa`, импортированный алиас логирующего helper'а учитывается; L3
  (warning) — обработчик только контрольного потока (`CancelledError`/
  `TimeoutError`/`StopAsyncIteration`) без лога и `contextlib.suppress(...)` без
  `noqa`; гейт валит только L1.
- **Хранение логов — вне приложения.** Приложение пишет только в `sys.stderr`
  (`StreamHandler`), файлового sink и встроенной ротации нет. В `prod` —
  JSON/`INFO`, `mask=true` fail-closed; `make up` пишет локальные append-only
  логи в `logs/` без retention, compose отдаёт поток stdout/stderr драйверу
  Docker. Production-контракт: хранение, ротацию и retention обеспечивает хост
  или внешний коллектор (драйвер Docker с `max-size`/`max-file`, `journald`,
  `fluentd`, `awslogs` и т.п.) в согласии с политикой PII; локальный `logs/` —
  не долговременное хранилище ([deployment](docs/arch/deployment.md#логи-хранение-ротация-и-приватность)).
- CLI-скрипты (`scripts/*`) с DSN/секретом в env санитизируют stderr: печатают
  `type(exc).__name__` и сообщение через общий санитайзер (DSN → `<dsn>`,
  пароль → `<secret>`); raw `str(exc)` запрещён.
- Producer и consumer метрик используют один контракт ключей и единиц:
  измерительный скрипт отдаёт подмножество через `--metrics-out` или явный
  конвертер; ручной маппинг и «угадывание» ключей не допускаются.
- Синтетический замер помечается `synthetic: true` в артефакте и не подаётся
  как production-триггер.

## 4. Конфигурация

- Приоритет: аргументы `load()` → env процесса → `environment/.env.local`
  (кроме prod) → `environment/.env.<APP_ENV>` → `environment/.env` → legacy
  `.env` → `config/<name>.<profile>.toml` → `config/<name>.toml` → `secrets_dir`.
- `APP_ENV=local|test|prod` задаётся только окружением процесса: значение в
  dotenv-файле игнорируется с `WARNING`, иначе профиль фиксировался бы файлом.
- Вложенность в env — двойное подчёркивание: `LLM_OLLAMA__NUM_CTX=8192`.
- Каждая подсистема владеет классом `BaseAppConfig`; файл `config/<name>.toml`
  существует, только если значение отличается от дефолта или несёт данные
  поставки. Секретов в TOML нет. Файл из одних дефолтов валит
  `tests/contract/test_config_files.py`: он молча замораживает значение, и
  будущая правка класса не применяется.
- Тексты интерфейса лежат в `config/i18n/{ru,en}.toml` и читаются `I18nConfig` без env и профильных оверлеев: это данные поставки, а не настройка стенда.
- Голосовой ввод: `SpeechConfig` (`SPEECH_*`). Отдельного `config/speech.toml`
  нет намеренно: все значения — дефолты класса, а файл из одних дефолтов
  «замораживает» их и валит `tests/contract/test_config_files.py`. Стенд правит
  модель и потоки через `environment/.env.local` (env приоритетнее файла).
- Файловая память: `FileMemoryConfig` (`FILE_MEMORY_*`), мастер-флаг
  `enabled=false` по умолчанию; отдельного `config/file_memory.toml` нет —
  все значения дефолты класса, стенд переопределяет через
  `environment/.env.local`. `curator_enabled`/`user_skills_enabled`/
  `product_memory_enabled` при выключенном мастере — декларации и не ошибка.
- `DATABASE_URL` — PostgreSQL DSN (`postgresql://...`; `+asyncpg`/`+psycopg`
  нормализуются в `psycopg`-conninfo). Отдельного UI-секрета больше нет.
- Наблюдаемость: `ObservabilityConfig` (`OBSERVABILITY_*`) — нейтральный выбор
  backend'а (`phoenix`/`langfuse`/`mlflow`/`opik`); явный `OBSERVABILITY_*`
  сильнее legacy `PhoenixTracingConfig` (`PHOENIX_*`, `config/tracing*.toml`),
  а ошибка в нём не откатывается к Phoenix. Добавление backend'а — SPI
  `src/infrastructure/observability`, не правка домена/агентов.
- Секреты: `SecretsVaultConfig` (`SECRETS_VAULT_*`) и KEK только из env
  (`SISYPHUS_SECRETS_KEK_V<N>`, `SISYPHUS_SECRETS_KEK_ACTIVE`); в `prod`
  отсутствие валидного активного KEK — fail-closed на границе запуска.
  Пользовательские LLM/MCP-ключи хранятся как непрозрачные `secret_refs`
  (`app.run_inputs.secret_refs`), а не открытым текстом в настройках/логах;
  ротация — `scripts/ops/rotate_secrets_kek.py`.
- Триггеры и `LISTEN/NOTIFY`: `ListenNotifyConfig` (`LISTEN_NOTIFY_*`,
  class default `enabled=false`, но в поставке `environment/.env.local.sample`
  и `.env.prod` задают `LISTEN_NOTIFY_ENABLED=true` после локального W7-замера;
  в `prod` включённый режим требует секрет, без DSN слушателя — честный
  `degraded` и polling fallback). Пользовательские cron/interval/event-триггеры
  и unattended-HITL описаны в `docs/arch/src_application_triggers.md`; слушатель
  UI — `pg_notify` с polling fallback, не обязательный транспорт.
- Куратор скиллов: `FILE_MEMORY_SKILL_CURATOR_*` / `DECISION_MODELS_SKILL_AUTOMODE_*`
  (по умолчанию выключены) — backend-предложения и ручной запуск; отдельного
  продуктового экрана настроек куратора/автономии на платформе нет.
- Фоновые задачи саб-агентов: `SubagentTasksConfig` (`SUBAGENT_TASKS_*`,
  дефолты класса, `enabled=false`/`auto_wake=false`): лимиты активных задач,
  фоновая квота и слоты worker'а, сроки, fan-in, автопродолжения и лимиты
  результата. Sandbox hardening (`SANDBOX_*` TTL/квоты/файловые лимиты,
  production fail-closed) и лимиты pass-by-reference MCP (`MCP_RESULT_*`)
  описаны в `docs/arch/config.md`; вложения чата включаются
  `config/features.toml` (`composer_attach = "on"`).

## 5. БД

- Два слоя хранения: прикладной (`app.*`) и LangGraph (`AsyncPostgresSaver`/
  `AsyncPostgresStore`, схема `langgraph`); пул `psycopg` общий
  (`docs/arch/src_agent_core_persistence.md`).
- **Миграции.** Новый SQL-файл — `db/migrations/<NNN_домен>/<порядок>_*.sql`;
  его путь обязан сортироваться **после последней применённой** (глобальный
  порядок: `db_manager.sh` отклоняет вклинивание). Приёмку миграции проверяй
  применением к существующей БД с живым ledger, а не только к свежей.
  Раскладка, ledger SHA-256, retention, backup/restore, роли release/runtime —
  `db/AGENTS.md`. `make db-verify` разбирает все SQL-файлы `db/` офлайн через
  `sqlglot`; PL/pgSQL и unsupported DDL считаются `Command` и проверяются
  применением к живой БД в CI `schema`.
- **Maintenance-ledger и retention-lag.** `maintenance/*.sql` — repeatable:
  `db_manager.sh cron`/`db-release` ведёт
  `app.maintenance_migrations(path, checksum, applied_at, applied_count)`,
  пропускает неизменённые файлы, переприменяет изменённые в одной транзакции и
  останавливается на удалённом записанном файле; функции обязаны быть
  идемпотентными. `060_retention_lag.sql` даёт read-only
  `maintenance.retention_lag()` (11 возрастных зон платформы + срез
  checkpoints/сирот), команда `db_manager.sh retention-lag` печатает backlog;
  parity условий и фактического удаления проверяет
  `tests/integration/test_retention_parity.py`.
  `make db-cleanup` печатает `result=<N|lock_busy> duration_ms=<ms>` (NULL при
  занятом advisory-lock = `lock_busy`, отличимо от `0`). Runtime-роль читает
  `app.maintenance_migrations` только read-only.
- **Порядок restore drill.** `scripts/db/restore_drill.py` сохраняет
  `restore → release → replay → verify` (release до replay: N-1 дамп ещё не
  содержит новых таблиц), `db_upgrade_smoke.py` проверяет апгрейд N-1 → head.
  `db_release.py` выдаёт runtime-роли DML на `app.*`, затем отзывает
  INSERT/UPDATE/DELETE на `app.schema_migrations` и
  `app.maintenance_migrations` (ledger read-only). Миграции `271`–`273` —
  частичные индексы sweep'ов, timing-колонки `app.run_metrics` и удаление
  дублирующего индекса (второй `DROP IF EXISTS` — безопасный no-op); `274`
  добавляет индексы LangGraph, `300` — `app.runs.trace_parent`, `310`/`320` —
  control plane и очередь куратора памяти, `330` — ветки разговоров, `340`
  удаляет Memory v1 (данные не мигрируются).
- **Новая user-таблица.** Появление таблицы с данными пользователя — один шаг:
  миграция + запись в `db/catalog.toml` (владелец, tier, PII, retention, путь
  удаления, source) + путь в `account_data_registry` или sweep + contract-тест
  `tests/contract/test_db_catalog.py`. Каталог — источник сроков для
  `security.md`, retention-таблицы и `docs/user/09-settings.md`; сверка —
  `uv run python scripts/db/db_catalog.py --check`. Миграция
  `357_subagent_tasks` добавляет `app.subagent_tasks`/`app.subagent_task_inputs`
  (T1, sensitive, удаление при удалении аккаунта) и расширяет CHECK
  `conversations_kind`/`runs_execution_class`/`notifications_*`; обе таблицы
  входят в `account_data_registry` и seed удаления аккаунта.
- **Финал и журнал.** В PostgreSQL финальный ответ пишется той же транзакцией, что
  terminal run; `completed` без восстановимой истории запрещён. Append/finalize
  сериализуют `seq` через `FOR UPDATE`, а `thread_id == conversation_id` —
  серверный инвариант. In-memory финализатор — отдельный неатомарный путь.
- **DB-gate.** `make check` может пропустить integration без PostgreSQL; для
  release обязателен `make check-db` / `pytest tests/integration --require-db`,
  skip без БД = fail. Restore drill в отдельную БД — часть DoD.
- `make.exe db-reset` удаляет volume — деструктивно, не запускай без запроса.

## 6. Тесты

- `pytest`: `pythonpath = .`, `asyncio_mode = auto`, маркеры `e2e`, `visual`,
  `live`. Тесты
  детерминированные: unit/contract — без внешних сервисов (сеть, платные LLM,
  Ollama; фейки и InMemory-адаптеры); integration/E2E — с контролируемыми
  локальными PostgreSQL/Chromium; live-провайдеры — отдельный opt-in.
- `tests/integration` — проверки на живом PostgreSQL: по умолчанию
  пропускаются (`pytest.skip`), если тестовая БД не задана, поэтому обычный
  `make check` может быть зелёным без неё. Для release это **не** приёмка:
  запускай `make.exe check-db` или `pytest tests/integration --require-db`,
  где skip = fail. Контракт очереди/фоновых задач дополнительно покрыт
  `tests/integration/test_postgres_subagent_*.py` и
  `tests/contract/test_sync_subagents_disabled.py`.
- DSN integration-тестов — только `SISYPHUS_TEST_DATABASE_URL` (fixtures
  `tests/integration/conftest.py`, раздел 6.1), fallback на `DATABASE_URL`/
  dev-DSN запрещён. Исключение — `test_sql_syntax.py`: его `DATABASE_URL` —
  контракт CI `schema`-job, мигрировать на test-DSN нельзя (job деградирует
  до skip). В WSL переменные до Windows `uv.exe` не всегда доходят —
  прокидывай через `cmd.exe /c "set SISYPHUS_TEST_DATABASE_URL=...&& uv run
  pytest tests/integration --require-db -q"`.
- Windows: `psycopg` async требует `SelectorEventLoop`, поэтому точка входа вызывает
  `run_compatible()`, а интеграционные тесты не меняют политику процесса
  (иначе Playwright теряет subprocess-транспорт). Сценарий с пулом выполняй
  синхронным тестом через `selector_run(coro)`: `await pg_pool_factory()` прямо
  в `async def` уходит в Proactor-цикл и падает `PoolTimeout`. Детали —
  `docs/plans/plan.md` (окружение).
- `tests/contract` — архитектурные границы; `tests/unit` — домен, use cases,
  адаптеры; `tests/e2e` — Playwright + реальный Reflex (прод-сборка), отдельный
  worker-процесс с детерминированным исполнителем и живой PostgreSQL.
- E2E без изолированной БД/PostgreSQL/миграций, при живом чужом lease или
  занятом порте 8913 не пропускается молча: `make.exe test-ui` передаёт
  `--require-ui`, где skip = fail. Он проверяет submit → lease → журнал → финал
  → reload → историю, а не только рендеринг.
- **E2E не ходит в dev-БД.** Целевой DSN — только `SISYPHUS_E2E_DATABASE_URL`
  (готовая отдельная БД) или `SISYPHUS_E2E_ADMIN_URL`, по которому
  `scripts/dev/e2e_runner.py` создаёт `sisyphus_e2e_<pid>_<hex>`, применяет
  `scripts/db/db_release.py` и удаляет её после прогона. Fallback на
  `DATABASE_URL`/dotenv запрещён, guard отвергает `sisyphus_dev`; дочерние
  UI/worker получают только target DSN (остальные DB-ключи очищаются).
  Без обоих env pytest пропускает E2E с инструкцией, а `make test-ui` падает
  (`--require-ui`); WSL → Windows: `cmd.exe /c "set SISYPHUS_E2E_ADMIN_URL=...&&
  make.exe test-ui"` (одной строкой в cmd.exe).
- **Новая user-таблица — seed для удаления.** Таблица, добавленная в
  `db/catalog.toml` и `account_data_registry`, должна получить seed-строку в
  `tests/integration/test_postgres_account_data.py` (с проверкой удаления A и
  сохранности sentinel-данных B). Иначе `make check` зелёный, а `make check-db`
  падает на инвентаризации только в интеграционном контуре.
- Новая миграция сначала применяется к локальной dev-БД (`make.exe db-setup`),
  затем запускаются E2E и полный гейт: E2E работает на изолированной E2E-БД
  (release применяется к ней с нуля runner'ом или заранее), а устаревшая схема
  даёт падения не по коду (например, accept читает новую таблицу). CI
  применяет миграции с нуля — там порядок другой.
- E2E-сценарии независимы (function-scope стека: свои процессы и данные);
  `networkidle` не используется — `domcontentloaded` + web-first assertions;
  ошибки helper-потоков передаются вызывающему коду; отказ по Origin
  классифицируется отдельно от транспортных ошибок.
- **Структура теста — Arrange / Act / Assert.** Тело теста делится на три
  явные части: подготовка данных и зависимостей, одно действие (вызов,
  событие, запрос), проверка результата. Если «act» распадается на несколько
  независимых действий — это несколько тестов; если assert проверяет два
  разных контракта — тоже. Комментарии-разделители `# Arrange` / `# Act` /
  `# Assert` допустимы и предпочтительны в длинных сценариях, но важнее
  фактическое разделение: подготовка не должна содержать проверок, а
  проверка — мутаций.
- Багфикс: сначала падающий regression-тест, затем исправление.
- Тестовая логика — в `tests/`: фикстуры, фейки и ассерты не живут в `src`.
- Тест, меняющий `os.environ` или глобальный кэш конфига, обязан восстанавливать
  состояние через `monkeypatch`/fixture. Утечка env после теста — дефект теста,
  даже если целевой тест зелёный.
- Тест режима, который задаёт окружение (Secure-cookie, `capture_content`,
  профили), фиксирует режим явно через `monkeypatch`, а не читает локальный
  `.env`: стенд с `SISYPHUS_SESSION_COOKIE_SECURE=0` не должен делать красным
  тест защищённой cookie.
- **Локальный `environment/.env.local` не влияет на unit/contract-тесты.**
  Тест, который читает или перезагружает конфиг (`rxconfig`, `BaseAppConfig`,
  `load_env_file`/`resolve_env_files`), изолирует dotenv-файлы стенда через
  `monkeypatch` загрузчика/путей, а не только удаляет переменные из
  `os.environ`: при импорте/reload конфиг снова читает `.env.local`. В
  subprocess-проверках загрузчик патчится до `import rxconfig` в дочернем
  процессе. Для `PersistenceConfig(dsn=None)`/`bootstrap_persistence`
  отключай dotenv-source явно (`monkeypatch.setattr(PersistenceConfig,
  'env_files', ())`), иначе локальный `DATABASE_URL` запускает реальное
  подключение к PostgreSQL с сетевым таймаутом; для `build_agent` с
  дефолтным провайдером передавай модель/патч `get_chat_model`, а не полагайся
  на `LLM_OLLAMA__MODEL` из `.env.local`.
- **Медленный unit-тест — дефект изоляции.** Проверяй `pytest --durations=30
  --durations-min=1`: секунды на unit-тесте обычно означают sleep/сетевой
  таймаут/чтение локального стенда; изолируй тест, а не жди.
- Integration-тесты с записью используют уникальные имена (PID/UUID/namespace
  прогона) и чистят только свои строки, роли и таблицы; глобальный
  `DELETE ... LIKE 'prefix%'` в общем дереве запрещён — допустимая форма
  префикса только `ns.like` текущего прогона.
- Фиксированные часы теста не смешиваются с `NOW()` БД: значения, которые код
  сравнивает с фиксированным `_NOW`, сейся параметрами от `_NOW`. Посев от
  живых часов БД расходится с фиксированной точкой по календарю, и тест,
  зелёный в момент написания, детонирует спустя сутки.
- Глобальные `list_*` (очереди, счётчики) не ассертятся точным числом: в общей
  тестовой БД остаются строки других прогонов. Проверяй через user/namespace-scoped
  метод (`list_pending_for_user`) или фильтр по своему `run_id`; клиентская
  фильтрация глобального результата ненадёжна из-за `LIMIT`.
- Гейт без браузера: `uv run pytest tests/unit tests/contract`.
- Coverage-порог — 75% (`[tool.coverage.report]` и `--cov-fail-under` в `Makefile`); mutation-тесты отдельно.
- Live-провайдеры: `SISYPHUS_LIVE_PROVIDERS=1 uv run pytest tests/live -m live -q`;
  без флага модуль пропускается и не ломает детерминированный gate.

## 6.1. Доказательная дисциплина тестирования

- Различай уровни доказательств: код прочитан; тест существует; тест исполнен;
  проверка прошла; покрытие измерено. Один уровень не означает следующий;
  статический аудит не называй прогоном. Coverage указывай только по
  артефакту измерения с командой, scope и SHA.
- Не называй контур зелёным по unit/contract-подмножеству: CI (10 job-ов)
  разделён на `gate` (lint/format/unit/contract + политики), `ty` (обязательный
  blocking full-scope type-check), `devtools-agent` (свой gate toolkit),
  `coverage` (unit/contract, порог 75 и package floors), `coverage-db`
  (unit/contract + integration с PostgreSQL, порог 75), `db-gate` (integration
  `--require-db`, skip = fail), `restore-drill` (backup → отдельная БД →
  restore → release → replay → verify), `schema` (синтаксис миграций, skip =
  fail), `audit` (зависимости, SBOM, OSV) и `browser-acceptance` (E2E и
  Chromium-тесты с `--require-ui`) — предусловия у них разные; все jobs идут
  на 3.14.10 (раньше matrix давал 12 экземпляров из-за 3.12 + 3.14.10);
  `make check` — локальный полный прогон без обязательности БД. В отчёте
  перечисляй выполненные команды и skipped/blocked проверки с причиной.
- Полный гейт упал на E2E: повтори целевой сценарий отдельно и укажи в отчёте
  обе команды и результаты. Повторный зелёный прогон не отменяет transient-сбой,
  но и не означает красный код; полный гейт при этом не называй зелёным.
- Для каждого пользовательского ресурса или действия проверяй владельца A,
  другого пользователя B и неаутентифицированного клиента. Principal — из
  серверной сессии: тест с `user_id` в аргументе use case не заменяет
  проверку authenticated boundary. После отказа проверяй неизменность БД,
  а не только тип исключения. Изоляция включает graph
  threads/checkpoints/store, memory, MCP grants, документы, exports и
  историю. Удаление данных A — вместе с сохранностью sentinel-данных B.
- Integration-тесты с записью работают через fixtures
  `tests/integration/conftest.py` и только с явной
  `SISYPHUS_TEST_DATABASE_URL`: fallback на `DATABASE_URL`/dev-DSN запрещён.
  Имена объектов — в namespace прогона; cleanup регистрируется после
  успешного seed, удаляет только своё и не должен перекрывать skip.
- Не подменяй concurrency-тест последовательными вызовами: независимые
  соединения и управляемая синхронизация (`asyncio.Barrier`). Для durable
  write проверяй состояние БД, журнал, версии и отсутствие частичного
  commit. Утверждая «одна транзакция», дай тест отката: сбой второй записи
  не оставляет первую. Владение запуском — пара `(worker_id, attempt)`:
  stale-попытка не пишет события и не финализирует запуск.
- Один тест — одна диагностируемая обязанность; длинный journey — отдельный
  smoke-сценарий. Dataset validation, deterministic runtime eval и model
  eval — разные контуры; каждый runtime predicate должен иметь исполняемый
  evaluator. Не ослабляй тест ради согласованности с ошибочной реализацией.
- Сначала scoped-контур по изменённым областям, затем полный `make check` /
  `test-ui`. Полный гейт запускай на стабильном снимке, когда в дереве нет чужих
  незакоммиченных изменений; в отчёте указывай снимок и что не запускалось.
- **Снимок аудита при движущемся HEAD.** Аудит или план, выполняемый во время
  параллельного workstream'а, фиксирует в шапке базовый SHA (где собран основной
  материал) и фактический HEAD на момент финализации; выводы сверяются с
  финальным снимком, ссылки на строки читаются по символу или функции, не по
  номеру. Если SHA нет в локальной истории (`git cat-file -t`), фиксируется
  «снимок не воспроизводим», и каждое утверждение сверяется по текущему коду.
- Изоляция процесса — часть теста: env, глобальные кэши, синглтоны и порты
  проверяй и отдельным запуском, и в наборе. «Зелёный отдельно, красный в
  наборе» — почти всегда shared state, а не случайность.

## 6a. UI на Reflex

UI-процесс (`make reflex-run`) только принимает запуски; исполняет
`make worker`; единственный канал — `app.run_events`. Специфика Reflex
(`llms.txt`, периметр UI, версия 0.12.1, polling, Windows-рантайм,
`docs/user/` как поставка, приёмка) — `src/ui_reflex/AGENTS.md`.

- Смена типа элемента навигации (ссылка → кнопка меню) — изменение
  JS-контракта: в том же изменении обновляй `assets/*.js` (`data-nav`,
  `data-nav-href`), горячие клавиши и E2E. Иначе хоткей продолжает кликать
  ссылку, а нажимает кнопку меню.
- **Единый конфиг внешнего вида** — `config/ui.toml`/`UiConfig`
  (`src/infrastructure/config/ui.py`): тема, токены, `TYPE.*`, `LAYOUT`,
  `COMPONENTS`; кегль текста берётся только из `TYPE.*` (литеральный
  `font_size` и Radix `size='1…9'` у текстовых компонентов запрещены).
  Распилы `chat/components`, `workspace/components/{settings,shell}`,
  `workspace/state.py`, `projection/chat.py` (и `run_repository_postgres.py`
  на backend) сохраняют публичные фасады; инспектор имеет 3 вкладки (план,
  действия, параметры), RU `plan_progress` — «Готово {done} из {total} шагов».
- **Клиентские оптимизации:** `assets/visible-poll.js` останавливает таймеры
  скрытой вкладки (`data-visible-poll`, `data-poll-interval`) и опрашивает сразу
  при возврате; `assets/anchors.{js,css}` подсвечивают активный якорь
  (`data-anchor-nav`); `chat/wire.py` публикует ленту `timeline`/`streaming_text`
  без лишних присваиваний. Стартеры `plan`/`memory`/`web` (`use_starter`)
  заполняют черновик локализованным промптом и не меняют агента; переключатель
  агентов скрыт при одном варианте (`show_agent_switcher = len(agent_options) > 1`;
  платформенный каталог — `assistant`, плюс `support_assistant` при включённом
  флаге).
- **`disabled` у `rx.segmented_control.root` — только через `custom_attrs`.**
  В Reflex 0.12.1 `SegmentedControlRoot` не объявляет prop `disabled`, поэтому
  `disabled=...` попадает в CSS-объект (`css: {disabled: ...}`), а не в
  DOM-атрибут. Передавай `custom_attrs={'disabled': <Var>}` (сохраняя
  `aria-label`/`data-*`) и проверяй структурным тестом дерева рендера, что
  `disabled` есть в props и отсутствует в `css`; обычная проверка подстроки
  `'disabled'` даёт ложный положительный результат.
- **Геометрия и приёмочные ловушки UI** (Radix-тултипы, ghost-кнопки в
  скроллящихся контейнерах, замеры `scrollWidth`/`clientWidth`,
  `getBoundingClientRect` вместо `locator.bounding_box`) — канон в
  `src/ui_reflex/AGENTS.md`: раздел «Приёмка» и правило ghost-кнопки. Здесь
  правила не дублируются.

## 7. Git, коммиты и окружение

- **Каждый крупный шаг — отдельный коммит.** Не смешивай рефакторинг, фичу и
  документацию в одном коммите; сообщение — в императиве, с причиной и границами.
- **Рабочее дерево в CRLF, файлы в HEAD — LF**, поэтому `git status` показывает
  изменёнными ~все файлы. Реальный diff смотри через
  `git diff --ignore-space-at-eol` или `git diff -w`; не «исправляй» переводы строк
  и не делай `git add -A`.
- Коммить только конкретные пути (`git add <path> ...`). Перед коммитом проверь
  `git diff --cached --stat`, чтобы не утащить CRLF-шум.
- **Двоичные файлы — только `git add`.** Нормализация переводов строк через
  `hash-object`/`update-index` применима к тексту; PNG/ICO/PDF/ZIP она
  повреждает (из файла пропадает байт `0x0D`). Проверка после коммита —
  открыть артефакт (`PIL`, `file`) из blob'а, а не из рабочего дерева.
- **Параллельные workstreams.** В дереве могут быть незакоммиченные файлы другого
  агента. Перед правкой перечитай файл: он мог измениться. Запрещены `git add -A`,
  `git stash`, `git restore`, `git checkout --` и `git reset` в общем дереве.
  Коммить только свои пути; после коммита проверь `git show --stat HEAD`, чтобы
  не утащить чужое. Чужие коммиты не переписывай, при конфликте — согласуй.
  При параллельной работе свой срез собирай в отдельном `git worktree` от
  целевой базы (или через временный индекс): чужой `git add`/коммит в общем
  дереве может захватить ваши незакоммиченные hunks.
- **Общий git-индекс и гонки HEAD.** Когда рядом коммитит второй исполнитель,
  `git add`/`git commit` в общем индексе могут захватить чужие staged-файлы, а HEAD
  сдвинуться между чтением и коммитом (`cannot lock ref 'HEAD': ... but expected ...`).
  Свой коммит собирай в отдельном индексе: через WSL-`git` с абсолютным WSL-путём
  внутри `.git/` (`GIT_INDEX_FILE=/mnt/c/.../.git/index-tmp git read-tree HEAD`)
  либо для `git.exe` через `cmd.exe /c "set GIT_INDEX_FILE=.git\index-tmp&&
  git.exe ..."` — префикс `GIT_INDEX_FILE=... git.exe` из WSL не передаёт
  переменную и молча работает с основным индексом; путь `/tmp` Windows-`git.exe`
  также не понимает. Затем точечный `git add`/`update-index` только своих путей и
  `GIT_INDEX_FILE=... git commit --no-verify`; после — `git show --stat HEAD` и удалить
  временный индекс. Файл с чужими hunks — версия «HEAD + только свои» через
  `git hash-object`/`git update-index --cacheinfo`. `commit` упал на lock ref — перечитай
  новый HEAD и повтори, не трогая чужие коммиты. После коммита синхронизируй
  основной индекс для своих путей с blob'ами нового `HEAD` (`update-index
  --cacheinfo`/`--force-remove`), иначе `git status` покажет ложные расхождения.
- **Чужой WIP в общем гейте.** Если `make check` краснеет на тесте вне твоих путей,
  а на чистом снимке HEAD он проходит, это незакоммиченный WIP другого агента:
  атрибутируй и не чини; для доказательства экспортируй HEAD (`git archive HEAD`
  во временный каталог) и прогони тест там.
- **Один владелец на общий файл.** Если в одном дереве работают два и более
  исполнителя, карта владельцев файлов фиксируется в брифах до старта. Файл-хаб
  (общие схемы инструментов, payload-конвертеры, общие DTO) получает ровно
  одного владельца; остальные не правят его даже точечно. Если правка нужна
  второму срезу, он делает сервисную часть и явно сообщает о стыке; стыковую
  правку вносит оркестратор после завершения обоих срезов и указывает, в какой
  коммит она вошла. Для существенных изменений хаба — последовательный запуск
  или вынос общих схем в отдельный модуль.
- **UI-срезы делят тему и оболочку.** `config/ui.toml`,
  `src/infrastructure/config/ui.py`, `src/ui_reflex/design/theme.py` и
  `design/tokens.py` — один хаб оформления: если один срез меняет палитру и
  токены, второй не добавляет туда свои поля и не переписывает их. Оболочка,
  которой нужны новые размеры или токены, либо получает их от владельца темы,
  либо использует уже существующие и фиксирует стык в отчёте. Перед правкой
  shell проверь `git diff` этих файлов: они могли измениться под тобой.
- **Смешанный файл двух workstream'ов.** Если чужой незакоммиченный фикс попал
  в файл, который нужно коммитить сейчас, допустим точечный staging: версия
  «HEAD + только свои куски» собирается вне рабочего дерева и ставится в индекс
  через `git hash-object --stdin --path=<путь>` + `git update-index --cacheinfo`;
  чужие правки остаются в рабочем дереве нетронутыми. Доказательством служит
  только гейт на экспорте индекса (`git checkout-index -a --prefix=<tmp>` +
  pytest/ty в экспорте): прогон по рабочему дереву проверяет не то
  содержимое, которое попадёт в коммит. Pre-commit hook частичный staging
  блокирует; штатный обход — `git commit --no-verify` (заявлен в самом hook'е),
  и каждое его использование раскрывается в отчёте вместе с результатом
  верификации индекса. После коммита синхронизируй основной индекс для своих
  путей с blob'ами нового `HEAD` (`git rev-parse HEAD:<путь>` +
  `git update-index --cacheinfo`), иначе `git status` показывает ложные
  расхождения, а следующий staging утащит устаревшую версию.
- **Общие стенды.** Для своих проверок поднимай отдельный compose project/порты;
  чужие контейнеры не останавливай и чужие volumes не удаляй.
- `Makefile` рассчитан на Windows `cmd.exe` + GnuWin32 `make 3.81`: никаких
  bash-конструкций (`&&`, `export`, `rm -rf`) в рецептах. POSIX-скрипты — через `sh`.

## 7.1. Синхронизация с Sisyphus

- Исходный Sisyphus — только чтение; правки и коммиты туда не вносятся.
  Перед синком фиксируй SHA отсечки и фактический HEAD/снимок источника; ветки
  источника могут разойтись (`local` ahead/behind `remote` при общем предке),
  поэтому remote-only коммиты переносятся отдельным учётом, а не теряются.
- Работай по diff'ам и снимкам: не копируй файлы целиком, если в платформе уже
  есть эквивалент или адаптация. 16 CRLF-файлов источника — шум, их не переноси.
- Сохраняй платформенные фиксы и переименования: `context_ref`,
  `allow_data_egress`, `product_tools`, `storage_backend`, таксономию
  `task.*`/`communication.*`, namespace `platform.*`, агентов `assistant` /
  `support_assistant` / `research_assistant`, скилл `structured-plan`,
  sha256 checkout, 10 CI job-ов/3.14.10, coverage floors, порядок
  `restore_drill`, `module_size` и локальные UI-фиксы (3 вкладки инспектора,
  RU `plan_progress`, отсутствие экранов исходного продукта).
- Прикладные домены, спеки, скиллы, промпты и продуктовые UI-сценарии
  источника, не входящие в платформу, не переносятся; движковые механизмы
  адаптируются к платформенным именам. Новые строки документации и кода не
  должны возвращать удалённую предметную терминологию (кроме провенанса
  ADR-0001 и genesis-записи `CHANGELOG.md`).
- После переноса проверяй исключения по контракт-тестам (`test_product_skills`,
  `test_db_catalog`, `test_agent_capabilities_contract`) и сканом добавленных
  строк на предметную лексику; гейты и приёмку синка перечисляй в отчёте с
  командами.
- Повторяющийся синк автоматизирован пакетом `devtools/sync` (CLI
  `python -m devtools.sync`; `make.exe sync-*`). Единый источник правил —
  `devtools/sync/sync_rules.toml` (исключения, переименования, адаптации,
  кластеры владения, модели, лексикон и разрешённый провенанс), состояние
  последнего среза — `devtools/sync/sync_state.toml`.
- Организационный процесс синка и ревью-гейты зафиксированы в skill
  `.skills/sync-sisyphus/SKILL.md`.
- Рабочий порядок: `status` → `plan` → `snapshot`/`briefs` → перенос по
  кластерам с worker/reviewer-брифами → `verify` и затронутые `gates` →
  `domain-trace` и `db-check` → зелёные гейты → `mirror` → `record`.
  `mirror` переносит коммиты снимками деревьев, сверяет SHA-256 сырых blob'ов
  (включая SHA-256 push-зеркало), проверяет tree parity и пушит только
  fast-forward после повторной сверки remote SHA; частичный push запрещён.
  `domain-trace` входит в `make check` и CI `gate`; `db-check` сверяет
  таблицы, views, индексы, maintenance-функции и retention-зоны источника с
  каталогом и SQL платформы. Детали — `docs/arch/devtools_sync.md`.

## 7a. Чистота после работы

Убирай за собой временные файлы, одноразовые скрипты, дампы, скриншоты,
архивы и сгенерированные артефакты, если они не нужны для результата.
Правило действует и в неотслеживаемых каталогах (`.skill-lab/`, `/tmp`,
`logs/`): чистота — часть завершения задачи, а не только `git status`.

Не удаляй `.venv`/venv, кэши инструментов, скомпилированные файлы, чужие
файлы и артефакты с явной долговременной ценностью (evidence, baseline,
release-артефакт). Перед удалением проверь владельца и назначение; удаляй
конкретные пути, не делай широкий `rm -rf`.

Перед финалом перечисли оставленные артефакты и их назначение; если чистить
нельзя — скажи почему.

## 8. Документация

- `docs/README.md` — реестр. Имя файла = путь до сущности с `/` → `_`
  (`docs/arch/src_agent_core_agents.md` описывает `src/agent_core/agents/`);
  файл уровня папки (`src_agent_core.md`, `src_application.md`,
  `src_infrastructure.md`) описывает пакет целиком.
- Один факт — в одном месте. Ссылайся на документ, не копируй его содержимое.
- Меняешь пакет, контракт, конфиг или тесты — в том же изменении обнови `.md`,
  создай новый для новой подсистемы, удали устаревший и почисти ссылки в реестре.
- Устаревший документ удаляется, а не «консервируется»: история есть в git.
  Документ, который описывает уже закрытый план, либо становится коротким
  архивным разделом профильного `arch`-файла, либо удаляется.
- Реестр может отставать от кода: при расхождении верь коду и правь документ.
- **Хвосты и рабочая память датируются сверкой.** Запись об открытом долге —
  в `docs/plans/plan.md`, `.project_docs/` или отчёте — несёт дату последней
  проверки по коду. Перед использованием или закрытием пункт сверяется с
  текущим деревом (файл:строка, тест, `grep`), а не с прежним документом:
  вердикт «подтверждён / уже исправлен / устарел». Уже покрытый пункт
  закрывается, а не повторяется в следующем отчёте.
- Перед добавлением проверь, нет ли уже подходящего файла: `docs/arch/` — как
  устроено, `docs/plans/plan.md` — задачи, окружение и рабочий контекст.
- Audit remediation: статус «закрыт» — только при regression-тесте, который
  падает без фикса; иначе «частично» или «принятое ограничение». Исходный
  audit-документ не переписывай, статус веди отдельным
  `docs/audit/*_remediation.md`.
- **Цикл аудита.** Черновик пишет независимый агент; до финализации его
  проверяет независимый ревьюер (дешёвая модель, high reasoning) с вердиктом
  «готов / требует доработки»; после финализации — кросс-ревью оркестратора:
  спот-проверка нагруженных находок по коду, сверка счётчиков и межаудитная
  согласованность. Замечание ревью принимается или отклоняется с
  доказательством, а не молча; исправления вносит автор аудита.
- **Ссылки в аудите — по символу.** Базовое правило — «Снимок аудита при
  движущемся HEAD»: line-номера фиксируются один раз с SHA снимка и при сдвиге
  HEAD не переносятся; следующая сверка снова идёт по функции, классу или
  константе. Утверждение «дерево равно HEAD» допустимо только с датой и командой
  `git diff <SHA> -- <пути>`: `git status` и `git diff` без явного сравнения с
  HEAD могут показать сохранённый индекс, а не рабочее дерево.

## 9. Definition of Done

- [ ] Проверены подходящие скиллы (при старте задачи и смене подсистемы); для
      глубокого Reflex — прочитан `https://reflex.dev/docs/llms.txt`
      (`src/ui_reflex/AGENTS.md`).
- [ ] Вертикальный срез: контракт → реализация → обработка отказов → тесты
      (без заглушек и `TODO` в критическом пути).
- [ ] `make.exe check` зелёный на стабильном снимке, для UI — `make.exe test-ui`,
      перед пушем — `make.exe check-all`; для изменений
      `src/ui_reflex` — дополнительно `make.exe test-ui` (нужен PostgreSQL и
      Chromium). Если полный гейт упал на E2E из-за занятого порта или чужого
      worker'а, это не «зелёный гейт»: перезапусти целевой сценарий и явно
      укажи, что именно проверено. Если полный гейт невозможно запустить из-за
      чужих незакоммиченных изменений, прогони scoped-контур и явно укажи, что
      полный гейт не запускался; не называй контур зелёным по подмножеству.
- [ ] Обновлены `.md` и реестр `docs/README.md`; битых ссылок нет.
- [ ] Открытые хвосты и рабочие заметки сверены с кодом, а не только с
      документами; у каждого есть дата сверки, устаревшие закрыты с
      доказательством.
- [ ] Временные файлы убраны; оставленные артефакты названы с назначением.
- [ ] Проведено независимое ревью саб-агентом по области: `code-reviewer`
      (Beam Contributor `#max` — `opencode-go/beam-contributor#max`, процедура —
      skill `platform-code-review`) для backend, агентного рантайма, SQL и
      архитектуры; `ui-reviewer` (Hy4 Flash `#high` —
      `opencode-go/hy4-flash#high`, fallback `opencode/hy4-flash-free#high`;
      у модели только `none`/`high`) — проверка корректности отображения:
      состояния экрана, видимость, контраст и темы, адаптивность,
      доступность, тексты. `ui-reviewer` не предлагает рефакторинг и
      перестройку кода. Смешанное изменение ревьюят оба. Beam Contributor всегда
      запускается в варианте `#max`, `#high` для него не используем. Ревьюер
      работает read-only: не правит файлы, не коммитит и не «улучшает» diff;
      при параллельном workstream он фиксирует в отчёте SHA/снимок и перед
      вердиктом перечитывает файлы, по которым были замечания. Если
      закреплённая модель ревьюера недоступна, берётся ближайшая активная модель
      того же семейства у того же провайдера, а замена фиксируется в отчёте.
      Замечания устранены до финального ответа.
- [ ] `uv.exe run python scripts/quality/semantic_noise.py` не даёт ошибок (раздел 10).
- [ ] Для изменения пользовательского ресурса — негативный ownership-сценарий
      (A/B) с проверкой неизменности БД; в отчёте перечислены непройденные
      контуры (E2E/DB/live) с причиной.
- [ ] По итогам задачи предложены (или явно признаны ненужными) правки в
      `AGENTS.md`: что замедлило работу, каких правил не хватило, какие
      формулировки были неоднозначны. Это предложение, а не разрешение менять
      файлы без запроса.

**Непредвиденное событие.** Неожиданный сбой, красный гейт без ясной причины,
расхождение кода с планом или аудитом и поведение против инварианта — сигнал
остановиться, а не починить молча. Зафиксируй факт там, где он виден (команда,
файл, строка), вынеси на независимую консультацию Beam Contributor `#max` и закрепи
консолидированное решение в плане или аудите; исправляй уже по нему, а не по
первой гипотезе. Локальный фикс до решения допустим только для восстановления
стенда или работоспособности процесса, и он раскрывается в отчёте вместе с
причиной, по которой решение ещё не согласовано. Симптом не закрывает
инцидент: `skip`/`xfail`, ослабление теста, новый `noqa` и «починилось само» —
это наблюдение, а не исправление.

В конце задачи коротко предложи пользователю такие правки. Не правь `AGENTS.md`
и скилл молча и не превращай это в обязательный список: только фактические
затруднения или подтверждённые улучшения.

## 10. Семантика комментариев, docstrings и логов

Код, docstring и сообщение лога — самодостаточные артефакты. Читатель не обязан
открывать другой файл, чтобы понять правило. Проверка: `uv.exe run python
scripts/quality/semantic_noise.py [пути]`; ошибки (N1, N1b, N2 ≥ 4 строк, N9) валят проверку.

- **N1. Ссылки на документы и номера.** Локальный контракт должен быть понятен
  без перехода по ссылке: если рядом с ссылкой сформулировано правило, ссылка на
  канонический документ разрешена. Ошибка — ссылка-заглушка без содержания
  («см. там»), а также номера требований и разделов: `§9.1`, `(H1)`, `(P0-3)`,
  «аудит harness», «раздел 6.2», «п. 3». `AGENTS.md` как источник правила не
  цитируй — сформулируй факт на месте. Исключение — литеральные имена артефактов:
  ключ `'AGENTS.md'` в Store, имя файла памяти; это данные, а не ссылка.
- **N2. Блоки `#`.** 3 подряд идущие строки — максимум того, что нужно для
  rationale; 4+ — почти всегда шум. Оставляй причину, ограничение или порядок,
  которые нельзя восстановить из кода. Не сжимай до потери смысла инварианты:
  порядок middleware, транзакции, lease/HITL, optimistic locking, PII/SSRF,
  причину `except`. Правило действует на весь репозиторий, а не только на
  Python: длинный блок в `*.toml`/`*.sh`, пересказывающий документ,
  удаляется или сжимается до сути плюс ссылка на канонический документ.
  Область проверки, исключения и метка легенды `#: legend <id>` —
  `docs/arch/lint_policy.md`.
- **N3. Комментарий объясняет «почему», а не «что».** `# получаем пользователя`
  перед `user = repo.get(...)` — шум; удалить.
- **N4. Лог — событие, а не рассказ.** Без хвостов-имён методов
  (`'запуск агента (ainvoke)'` → `'агент запущен'`) и без пересказа бизнес-правил
  (`'… приостановлено для подтверждения пользователем (HITL interrupt)'` →
  `'агент приостановлен (HITL)'`). Сообщение — по-русски и кратко; ключи `extra`
  и структурные поля не переводятся. Причина и контекст — в `extra`; уровень лога
  и набор полей не меняются ради формулировки.
- **N5. Docstring — контракт, не пересказ.** Не дублируй имя и типы
  (`Args: user_id: идентификатор пользователя` у `get_user`), не повторяй
  docstring модуля в классе и методе. Обязательно сохраняй invariants, `Raises`,
  побочные эффекты, ограничения и требования безопасности.
- **N7. Историю — в git.** «Раньше было», «больше не», «legacy-путь» допустимы
  только если описывают действующий контракт совместимости. Иначе — позитивно:
  что происходит сейчас.
- **N9. Маркеры.** `TODO`/`FIXME`/`XXX`/`HACK` в критическом пути запрещены:
  либо устрани причину, либо сформулируй проверяемое ограничение.
- **Продукт — не комментарий.** Пользовательские тексты ошибок, промпты и
  UI-строки меняются только осознанно и с тестом; это не «шум».
- Правка комментария не меняет поведение: если для ясности нужен рефакторинг
  кода — это отдельный шаг, а не маскировка шума.

## 11. Dev-toolkit агента (`devtools/agent`)

Отдельный read-only проект на Python 3.14 со своим `uv.lock` и strict-`ty`
(`make.exe agent-toolkit-check`: ruff + format + ty strict + pytest); основной
канал — MCP (`sisyphus`/`playwright`/`phoenix` плюс внешний `github`),
без PII и секретов, честные `skipped`/`blocked`, чужие процессы не убиваются.
Запись GitHub MCP в удалённый репозиторий — заголовок и тело PR, комментарии,
review, создание PR — требует ручного подтверждения: правило `github_* → ask`
в конфиге клиента стоит перед `allow` для чтения и публикации в ветку, поэтому
новый write-тул подхватывает подтверждение без правки правил. Публикация
изменений (`push_files`, `git.exe push`) разрешена решением владельца. Полные
правила, команды и подключение MCP-клиентов — `devtools/agent/AGENTS.md` и
`docs/arch/devtools_agent.md`.

Рядом живут самостоятельные devtools-пакеты `devtools/audit`, `devtools/bench`
и `devtools/sync`: они не импортируются из `src/`, не входят в продуктовый
образ и проверяются общим `ruff`/`ty` (кроме отдельного проекта
`devtools/agent`). Для `devtools/sync` quality-гейт
`scripts/quality/domain_trace.py --check` исполняется в `make check`, CI `gate`
и полном режиме `pre_commit.sh`; конфиг и состояние —
`devtools/sync/sync_rules.toml` и `devtools/sync/sync_state.toml`, команды —
`python -m devtools.sync`. Документ — `docs/arch/devtools_sync.md`.
