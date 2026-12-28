# Sisyphus Platform

Базовый agentic workspace: агент принимает задачи в чате, исполняет их как
durable-запуски в отдельном worker, а любые значимые действия предлагает
как подтверждения и применяет только после вашего решения.

**Стек:** Python 3.14.10 · `uv` 0.14.0 · Reflex 0.12.1 · deepagents 0.7.53
(LangChain 1.7.0 / LangGraph 1.3.5) · PostgreSQL 16 · Arize Phoenix v23.2.0
(опционально).
**Запуск:** `make.exe up` → <http://localhost:8913> · **Документация:**
[docs/README.md](docs/README.md)

> **Статус: рабочий вертикальный срез, не production-ready.**
> **Работает:** workspace, durable runs, HITL-подтверждения, история, файловая
> память (opt-in) и свои MCP (opt-in).
> **Нет:** production-auth (OIDC/BFF), TLS/CSP и multi-tenant — UI не должен быть
> доступен извне без reverse proxy.

## Что это

Публичная база агентного workspace: движок, который принимает запрос,
исполняет его переживаемым запуском и останавливается там, где нужно решение
человека. Центральная идея — не переписка, а контролируемое действие:

- **Подтверждение вместо автономии.** Обращение в поддержку или вызов внешнего
  инструмента приходят как предложение с аргументами/текстом, основанием и
  последствием и применяются только после решения пользователя. Рутину (план,
  промежуточные шаги) агент ведёт сам.
- **Durable-исполнение.** Запуск живёт в PostgreSQL: lease, журнал событий и
  финал переживают рестарт worker; честные статусы вместо «починилось само».
- **Честная неопределённость.** Отсутствие данных — не доказательство
  отсутствия факта; непроверенный вывод помечается оговоркой.
- **Приватность по умолчанию.** Пользовательские тексты и ключи не попадают в
  логи и спаны Phoenix; локальная модель не уходит в облако без явного
  разрешения.

## Что уже работает

| Возможность | Статус |
|---|---|
| Workspace: «Сегодня», чат, история, цели, исследования, память, подключения | ✅ |
| Уведомления владельца и поддержка: справка, диагностика запуска | ✅ |
| Голосовой ввод: локальный STT на CPU, без внешнего сервиса | ✅ |
| Чат с восстановлением после reload, остановка запуска, оценки ответа, рассуждения, live-sync, черновики по разговорам и переписывание реплики в новую ветку | ✅ |
| HITL: proposal → diff → approve/reject (с необязательной причиной) → durable resume, история решений и квитанция `approval.resolved` | ✅ |
| Citations ответа из памяти и Evidence Drawer (`GET /api/v1/citations/detail`) | ✅ |
| Durable runs: lease, журнал событий, отмена, переживает рестарт | ✅ |
| Цели: делегированный результат с бюджетом, шагами и проверкой готовности | ✅ |
| Фоновые исследования: карточка 1:1 с durable-запуском и системный `research_assistant` | ✅ |
| Conversation sharing: read-only ссылка со срезом и отзывом | ✅ |
| Веб-поиск: один инструмент, Exa/ddgs, квоты | ✅ |
| API `/api/v1` и отзываемые CLI-токены (Bearer) | ✅ |
| Локальная auth: пользователи, opaque-сессии, лимит входа, CSRF | ✅ |
| Удаление аккаунта и данных | ✅ |
| Файловая память S3: Markdown-файлы, куратор, inbox и пользовательские скиллы | opt-in |
| Пользовательские HTTP MCP-коннекторы: гранты, HITL, аудит | opt-in |
| Screening вызовов инструментов: режим `shadow`, порты и egress-политика | opt-in |
| Наблюдаемость: JSON-логи, Phoenix-трейсы, `app.run_metrics` | ✅ (end-to-end trace и SLO-метрики — в работе) |
| Production-auth, TLS/CSP, multi-tenant | planned |

`opt-in` — код есть, в дефолтной конфигурации выключено: файловая память
требует `FILE_MEMORY_ENABLED=true` (по умолчанию `false`) и процесса
`make.exe memory-worker` (куратор; или unified `task-worker`), свои MCP —
`MCP_USER_CONNECTORS_ENABLED`. Phoenix включён по умолчанию: `make.exe up` поднимает
коллектор профилем `observability`.

## Быстрый старт

Нужны Python 3.14.10 + `uv` 0.14.0, Docker (PostgreSQL и Phoenix) и Chromium
только для E2E. Если репозиторий на Windows-хосте, а шелл в WSL — вызывайте `uv.exe`,
`make.exe`, `git.exe`: голые имена там не резолвятся.

```sh
make.exe env        # environment/.env.local из шаблона (существующий не трогает)
make.exe deps       # uv sync --locked
make.exe db-setup   # PostgreSQL и миграции
make.exe worker     # отдельным терминалом: исполняет запуски
make.exe reflex-run # UI на http://localhost:8913
```

Или всё сразу: `make.exe up` (postgres + phoenix + s3 + worker + memory-worker +
UI). Откройте <http://localhost:8913>; bootstrap-пользователь `admin` создаётся
только если в `environment/.env.local` заданы `SISYPHUS_BOOTSTRAP_USERNAME` и
`SISYPHUS_BOOTSTRAP_PASSWORD` — впишите пароль до первого запуска. Полный dev-стенд
одной командой — `make.exe dev` (env + deps + db-setup + UI; worker — отдельным
терминалом). Контейнерный стенд prod-like — `make.exe stand`, UI доступен на
<https://localhost:8443> (self-signed TLS); `make.exe stand-status` и
`make.exe stand-logs` — состояние и логи.

```sh
make.exe check     # ruff, format, ty, policy-линты, unit+contract, coverage ≥ 75%
make.exe check-db  # integration на живом PostgreSQL, skip = fail
make.exe ui-build  # полная prod-сборка фронтенда + manifest свежести
make.exe test-ui   # Playwright E2E + Chromium-тесты; изолированная E2E-БД и Chromium
```

`make.exe test-ui` не использует dev-БД: нужен `SISYPHUS_E2E_DATABASE_URL`
(готовая отдельная БД) или `SISYPHUS_E2E_ADMIN_URL` (runner создаст и удалит
`sisyphus_e2e_<pid>_<hex>`, применив release); точечно —
`make.exe test-ui TARGET=tests/e2e/test_x.py::test_y`. `make up` и E2E
переиспользуют свежую prebuilt-сборку по manifest `.web/.sisyphus-ui-build.json`
(force — `SISYPHUS_UI_REBUILD=1`/`SISYPHUS_E2E_REBUILD=1`), а
`make.exe reflex-compile` делает только Python-компиляцию.

Перед пушем — `make.exe check-all` (check → check-db → test-ui).
CI повторяет это job'ами `gate` и `coverage` (Python 3.14.10),
`devtools-agent` (3.14.10), `ty` (blocking full-scope), `coverage-db`,
`db-gate`, `schema`, `restore-drill`, `browser-acceptance`, `audit`.

## Как проходит запуск

UI только принимает запуск, исполняет отдельный worker; единственный канал
между ними — журнал событий `app.run_events`.

```mermaid
sequenceDiagram
    participant U as UI
    participant DB as PostgreSQL
    participant W as worker
    U->>DB: accept turn → app.runs (accepted)
    W->>DB: claim(lease, attempt)
    W->>W: executor.stream / resume
    loop пока идёт работа
        W->>DB: app.run_events (seq++)
        U->>DB: polling GetRunSnapshotQuery
    end
    alt действие требует подтверждения
        W-->>DB: proposal (before, base_version)
        U->>DB: approve | reject → resume
    end
    W->>DB: терминальный статус + финальный ответ, одной транзакцией
```

Инварианты, которые нельзя ослабить:

- Запуск durable **до** старта исполнения; владение — пара `(worker_id, attempt)`,
  поэтому протухшая попытка не дописывает журнал.
- `degraded` — терминальный и честный статус: лимит, бюджет или неизвестный
  исход write-инструмента не превращаются в `completed`.
- Side effect до `interrupt()` не выполняется; клиент присылает `proposal_id`
  и решение, а не содержимое действия.

Подробно: [src_application_runs](docs/arch/src_application_runs.md),
[src_application_hitl](docs/arch/src_application_hitl.md),
[events](docs/reference/events.md).

## Архитектура

Домен и application не знают про UI, БД и LLM-фреймворки; зависимости собираются
в composition root, направления импортов проверяет контрактный тест.

```text
src/
├── domain/          # сущности, value objects, порты; 0 фреймворков
├── application/     # DTO, use cases, события, ошибки
├── agent_core/      # deepagents: models, harness, agents, mcp, registry, prompts, persistence
├── infrastructure/  # config, logging, masking, http, search, llm, mcp, screening, sandbox, storage, support, security
├── bootstrap/       # composition root: AppContainer, entrypoints, tools, agents
└── ui_reflex/       # тонкий Reflex-адаптер: state, components, projection
```

Три уровня настроек не смешиваются: `AgentSpec` (`config/agents.toml`) —
продуктовый режим, `ProviderProfile` (`config/llm.toml`) — подключение LLM,
`HarnessProfile` (`config/harness.toml`) — поведение рантайма под семейство
моделей; инструменты подключает composition root, а не спека. Карта
«возможность → модули слоёв» — [capabilities](docs/arch/capabilities.md),
границы и контракты — [src_agent_core](docs/arch/src_agent_core.md),
[src_application](docs/arch/src_application.md),
[src_bootstrap](docs/arch/src_bootstrap.md).

## Данные и приватность

- Два слоя PostgreSQL: прикладной `app.*` (runs, conversations, messages с
  `metadata.citations`, proposals/decisions с причиной отказа, control plane
  памяти, mcp, goals, notifications, research_tasks, api_tokens, users) и
  LangGraph в схеме `langgraph`; пул `psycopg` общий. Контент файловой
  памяти, inbox, skills и исходные файлы пользователя лежат в приватном S3;
  PostgreSQL хранит только метаданные. Каталог таблиц с владельцем, PII,
  retention и путём удаления — `db/catalog.toml`, эксплуатация — `db/AGENTS.md`.
- Подтверждаемые данные меняются только через approval use case — проверка
  владельца и optimistic locking по версии.
- Retention: `app.run_events` — 30 дней, `app.messages` и checkpoints —
  6 месяцев, `app.run_messages` — сутки после терминала; функции
  `maintenance.purge_*`. Автозапуск требует `pg_cron`, без него очистка вручную:
  `make.exe db-cleanup`.
- Секреты и PII маскируются до записи в лог (`mask=true` по умолчанию). В спанах
  маскирование атрибутов включает production-профиль (`tracing.prod.toml`), а
  тексты промптов и ответов пишет только локальный: `capture_content=true` в
  `config/tracing.toml`, `false` в prod-оверлее. Значения Secret Vault — не
  короче 12 символов; `display_hint` показывает 2+2 только для значений ≥16.
  Citations и причина отклонения в `app.decisions` не раскрываются в share;
  пользовательские LLM-запросы идут через guarded HTTP-транспорт (metadata/
  link-local запрещены всегда).
- `LISTEN/NOTIFY`: в поставке включён (`LISTEN_NOTIFY_ENABLED=true` в
  `environment/.env.local.sample`/`.env.prod`) после локального замера, с
  polling fallback; class default остаётся `false`, в `prod` нужен секрет
  канала, без DSN слушателя — `degraded` и polling.
- S3 — приватное хранилище контента памяти, inbox, skills и исходных файлов
  пользователя (TTL 3 дня, fail-closed): без него S3-операции честно отказывают,
  а не подменяются БД.
- Периметр: loopback в локальном профиле и `0.0.0.0` в контейнере за reverse
  proxy; CORS — явный allowlist, TLS/HSTS/CSP — на прокси.

## Конфигурация

Все параметры — в `config/*.toml` и env; секретов в TOML нет. Приоритет
источников, профили и правила подсистем — [config](docs/arch/config.md);
`APP_ENV` (`local|test|prod`) задаётся только окружением процесса.

| Файл | Назначение |
|---|---|
| `config/agents.toml` | лимиты, retries, capabilities, delegation |
| `config/llm.toml` | провайдеры, модели, `[pricing]` для `cost_usd` |
| `config/harness.toml` | правила tool-calling/reasoning под семейство LLM |
| `config/tracing.toml` | Phoenix: probe/autostart/required, приватность |
| `config/ui.toml` | тема, токены и геометрия shell |

Файловая память (`FILE_MEMORY_*`, мастер-флаг `FILE_MEMORY_ENABLED` по умолчанию
выключен) настраивается только окружением: отдельного `config/file_memory.toml`
нет.

Полный перечень ключей — `environment/.env.local.sample` (локальный стенд) и `environment/.env.prod` (production).

## Ограничения

- **Auth.** Локальная session выдаёт HttpOnly-cookie, мутации `/auth/*` защищены
  CSRF и Origin; production-auth не выбран.
- **Worker.** По умолчанию один run-worker (advisory lock, второй процесс
  выходит с кодом 4); `SISYPHUS_WORKER_ALLOW_MULTIPLE=true` разрешает несколько,
  `interrupted` автоматически не повторяется —
  [worker_instances](docs/arch/worker_instances.md).
- **Стоимость.** `cost_usd` считается по `[pricing]` в `config/llm.toml`, лимиты
  задаются в `AgentSpec` и `HarnessProfile`; локальный Ollama дешевле, но
  медленнее.

Открытые задачи, долги и решения — [docs/plans/plan.md](docs/plans/plan.md).

## Документация

| Кому или что | Куда |
|---|---|
| Пользователю интерфейса | [docs/user/README.md](docs/user/README.md) |
| Разработчику: маршруты по задачам | [docs/README.md](docs/README.md) |
| Агенту, который правит код | [AGENTS.md](AGENTS.md) → локальные `AGENTS.md` каталогов |
| Эксплуатация и деплой | [deployment](docs/arch/deployment.md) |
| Открытые задачи и долги | [docs/plans/plan.md](docs/plans/plan.md) |
| Dev-toolkit для агента | [devtools/agent/README.md](devtools/agent/README.md) |

Один факт живёт в одном месте, остальные документы ссылаются. Устаревший документ
удаляется — история остаётся в git.

## Лицензия

Проприетарная: использование, копирование и распространение без отдельного
письменного соглашения запрещены. Условия — [LICENSE](LICENSE), сторонние
компоненты — [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
