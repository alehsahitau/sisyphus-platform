# Документация Sisyphus Platform

Точка входа в инженерную документацию: реестр файлов и маршруты «с чего начать»
под конкретную задачу. Продуктовый обзор и быстрый старт — в корневом
[README](../README.md); правила разработки, инварианты и гейты — в
[AGENTS.md](../AGENTS.md) и локальных `AGENTS.md` каталогов.

> Документ описывает действующее состояние платформы: durable async subagents,
> generic pre-action review, compaction и инспектор контекста, activity redesign,
> вложения, автоматизации/webhooks и Plotly-графики.

## С чего начать

Одна таблица вместо «прочитайте всё»: маршрут называет канонический документ и
не пересказывает его.

| Задача | С чего начать |
|---|---|
| Впервые в проекте | корневой [README](../README.md) → [capabilities](arch/capabilities.md) → [deployment](arch/deployment.md) |
| Найти модули по возможности | [capabilities](arch/capabilities.md) — карта «возможность → слои» |
| Понять жизненный цикл запуска | [src_application_runs](arch/src_application_runs.md) → [src_infrastructure_agent_runtime](arch/src_infrastructure_agent_runtime.md) → [worker_instances](arch/worker_instances.md) → [events](reference/events.md) |
| Память, куратор и скиллы | [src_application_memory](arch/src_application_memory.md) → [src_agent_core_memory](arch/src_agent_core_memory.md) → [src_application_hitl](arch/src_application_hitl.md) |
| Добавить/изменить инструмент агента | [src_bootstrap](arch/src_bootstrap.md) → [src_agent_core_agents](arch/src_agent_core_agents.md); если инструмент эмитит события — [events](reference/events.md) |
| Добавить продуктовый скилл агенту | [src_agent_core_skills](arch/src_agent_core_skills.md) (формат, источники, контракт-тесты) |
| Править агентное ядро | [src_agent_core](arch/src_agent_core.md) + `src/agent_core/AGENTS.md` |
| Свой LLM-провайдер и выбор модели | [src_infrastructure_llm](arch/src_infrastructure_llm.md) → [src_agent_core_models](arch/src_agent_core_models.md) → [src_agent_core_harness](arch/src_agent_core_harness.md) |
| Веб-поиск и провайдеры поиска | [src_infrastructure_search](arch/src_infrastructure_search.md) → [src_infrastructure_persistence](arch/src_infrastructure_persistence.md) |
| Голосовой ввод в чате | [src_infrastructure_speech](arch/src_infrastructure_speech.md) → [src_ui_reflex](arch/src_ui_reflex.md) → `SPEECH_*` |
| Изменить БД, миграции, retention | `db/AGENTS.md` → `db/catalog.toml` (владелец, tier, PII, retention, удаление) → [src_agent_core_persistence](arch/src_agent_core_persistence.md) → [src_infrastructure_persistence](arch/src_infrastructure_persistence.md) |
| Триггеры, расписания и автоматизации | [src_application_triggers](arch/src_application_triggers.md) → [src_infrastructure_persistence](arch/src_infrastructure_persistence.md) → [config](arch/config.md) |
| Фоновые задачи саб-агентов и pre-action review | [src_application_subagent_tasks](arch/src_application_subagent_tasks.md) → [src_agent_core_agents](arch/src_agent_core_agents.md) → [src_infrastructure_sandbox](arch/src_infrastructure_sandbox.md) |
| Compaction, оценка контекста и вложения чата | [src_agent_core_agents](arch/src_agent_core_agents.md) → [src_infrastructure_agent_runtime](arch/src_infrastructure_agent_runtime.md) → [src_ui_reflex](arch/src_ui_reflex.md) |
| Наблюдаемость и трейсинг | [src_infrastructure_observability](arch/src_infrastructure_observability.md) → [src_agent_core_agent_tracing](arch/src_agent_core_agent_tracing.md) → [config](arch/config.md) |
| Терминальный клиент (CLI/TUI) | [sisyphus-cli](https://github.com/alehsahitau/sisyphus-cli) (отдельный репозиторий) → [view-API](arch/src_ui_reflex.md) |
| UI: устройство адаптера | [src_ui_reflex](arch/src_ui_reflex.md) + `src/ui_reflex/AGENTS.md` |
| Спроектировать или изменить UX/UI | [agentic_ux](reference/agentic_ux.md) — состояния операции, HITL, evidence, a11y и performance |
| Citations и Evidence Drawer | [src_application_citations](arch/src_application_citations.md) → [src_ui_reflex](arch/src_ui_reflex.md) (раздел «Citations в UI и Evidence Drawer») |
| HITL: причина отказа, история решений, квитанции | [src_application_hitl](arch/src_application_hitl.md) → [src_application_runs](arch/src_application_runs.md) → [events](reference/events.md) |
| Уведомления владельца | [src_application_notifications](arch/src_application_notifications.md) → [notifications](plans/notifications.md) |
| Триггеры и LISTEN/NOTIFY | [src_application_triggers](arch/src_application_triggers.md) → [src_ui_reflex](arch/src_ui_reflex.md) → [config](arch/config.md) |
| Prebuilt-фронтенд и manifest | [src_ui_reflex](arch/src_ui_reflex.md) (раздел «Запуск») → `src/ui_reflex/AGENTS.md` → `scripts/README.md` |
| E2E в изолированной БД | [deployment](arch/deployment.md) (раздел «E2E-приёмка») → `scripts/README.md` (`dev/e2e_db.py`, `dev/e2e_runner.py`) → `src/ui_reflex/AGENTS.md` |
| Безопасность и приватность | [security](arch/security.md) → [src_agent_core_mcp](arch/src_agent_core_mcp.md) → [src_application_user_mcp](arch/src_application_user_mcp.md) |
| Деплой и эксплуатация | [deployment](arch/deployment.md) → [devtools_audit](arch/devtools_audit.md) → [plan](plans/plan.md) |
| Повторяющийся синк Sisyphus | [devtools_sync](arch/devtools_sync.md) → [CHANGELOG](../CHANGELOG.md) |
| Скрипты и операторские команды | `scripts/README.md` (группа, назначение, кто вызывает) → [deployment](arch/deployment.md) |
| Пользовательская справка | [user/README](user/README.md) — это поставка внутри образа UI |
| Помощь и диагностика запуска | [src_application_support](arch/src_application_support.md) → [src_bootstrap](arch/src_bootstrap.md) → [src_agent_core_agents](arch/src_agent_core_agents.md) |
| Аудиты и статус исправлений | [audit/README](audit/README.md) — индекс текущих срезов, статусов исправлений и истории закрытых аудитов (git); правило статусов — корневой `AGENTS.md` |
| Что не сделано | [plan](plans/plan.md) |
| Происхождение базы и дрейф | [ADR-0001](adr/0001-engine-extraction.md) → [CHANGELOG](../CHANGELOG.md) |

## Что где лежит

| Папка | Что внутри | Уровень |
|---|---|---|
| `docs/arch/` | Как слой устроен и почему: контракты, инварианты, границы | пакет/папка |
| `docs/reference/` | Сквозные контракты и справочники: каталог событий (producer, consumer, payload, статус) и модель пользовательской операции (agentic UX) | контракт |
| `docs/plans/` | Единый план: открытые задачи, долги, тестовый контур, операции и чек-листы | задача |
| `docs/audit/` | Срезы аудитов с доказательствами и отдельные remediation-статусы | срез |
| `docs/user/` | Пользовательская документация: что видно в интерфейсе и как этим пользоваться | раздел UI |
| `docs/adr/` | Решения об архитектуре базы: границы выноса движка и их последствия | решение |

`docs/reference/` — место для контрактов, которые пересекают слои и не
принадлежат одному пакету; здесь же фиксируется статус `implemented`/`reserved`
и тесты, подтверждающие поведение.

UI — только Reflex (`src/ui_reflex`).

Правило имён: имя файла — путь до сущности, где `/` заменён на `_`
(`docs/arch/src_agent_core_agents.md` описывает `src/agent_core/agents/`).
Файл уровня папки (`src_agent_core.md`, `src_application.md`,
`src_infrastructure.md`) описывает пакет целиком.

Последний `_`-сегмент — это имя подпакета или модуля, а не отдельный пакет:
`docs/arch/src_application_runs.md` описывает `src/application/runs/`, и
пакета `src/application_runs/` не существует. Всё, что стоит до последнего
сегмента, — реальный путь в `src/`.

## user

Пользовательская справка — поставка внутри образа UI. Её карта разделов живёт в
[user/README](user/README.md): там порядок экранов, описания `01-start` …
`15-research`, FAQ и словарь. Здесь файлы не дублируются, чтобы описания
не разошлись с картой.

## reference

- [events](reference/events.md) — каталог событий запуска: producer, consumer, payload, статус.
- [agentic_ux](reference/agentic_ux.md) — общая модель операции, HITL, evidence, a11y и performance.

## arch

- [capabilities](arch/capabilities.md) — навигационная карта: возможность → модули слоёв.
- [src_agent_core](arch/src_agent_core.md) — композиция ядра, слои и границы.
- [src_domain](arch/src_domain.md) — сущности, value objects, порты и инварианты домена.
- [security](arch/security.md) — периметр UI, auth-вектор, приватность и чек-лист внешнего доступа.
- [devtools_audit](arch/devtools_audit.md) — контур аудита: зависимости, SBOM, perf, mutation.
- [devtools_sync](arch/devtools_sync.md) — повторяющийся синк Sisyphus: state, plan/briefs, verify/domain-trace, mirror, db-check и gates.
- [src_bootstrap](arch/src_bootstrap.md) — composition root, порядок сборки и границы.
- [src_agent_core_models](arch/src_agent_core_models.md) — `ProviderProfile` → модель, кэш, конструкторы, health-check.
- [src_agent_core_harness](arch/src_agent_core_harness.md) — `HarnessProfile`, схемы/`think`, fallback, rate limiting.
- [src_agent_core_agent_tracing](arch/src_agent_core_agent_tracing.md) — OpenTelemetry/OpenInference → адаптеры backend'ов и приватность.
- [src_agent_core_agents](arch/src_agent_core_agents.md) — middleware, бюджеты, ретраи, durable async-воркеры, pre-action review, compaction и HITL.
- [src_agent_core_registry](arch/src_agent_core_registry.md) — `AgentRegistry`, ACL, `warmup`, `bind_persistence`.
- [src_agent_core_prompts](arch/src_agent_core_prompts.md) — `PromptRegistry` и изоляция недоверенного ввода.
- [src_agent_core_memory](arch/src_agent_core_memory.md) — продуктовая память (`library/`, 2 файла), каталог и контракт куратора.
- [src_agent_core_skills](arch/src_agent_core_skills.md) — библиотека продуктовых скиллов и `PackagedSkillsBackend` (`/skills/`).
- [src_agent_core_persistence](arch/src_agent_core_persistence.md) — checkpointer, store, явный fallback и Windows/conninfo.
- [src_agent_core_state_projection](arch/src_agent_core_state_projection.md) — нейтральные проекции состояния (`todos`, текст).
- [src_agent_core_mcp](arch/src_agent_core_mcp.md) — MCP-клиент (stdio/HTTP), default-deny и remote opt-in.
- [src_application_user_mcp](arch/src_application_user_mcp.md) — пользовательские HTTP MCP: каталог, гранты, ключ, HITL.
- [src_application](arch/src_application.md) — конверт событий, `EventKind`, `RunStatus`, ошибки.
- [src_application_citations](arch/src_application_citations.md) — citations ответа (memory-only): контракт, run-scoped ledger, owner-scoped детали и санитизация.
- [src_application_support](arch/src_application_support.md) — поддержка: справка, диагностика запуска, read-only границы.
- [src_application_notifications](arch/src_application_notifications.md) — уведомления владельца: виды, порт, флаг, retention.
- [src_application_goals](arch/src_application_goals.md) — цели: статусы, артефакт, бюджет, хранение.
- [src_application_research_tasks](arch/src_application_research_tasks.md) — фоновые исследования: карточка 1:1 с durable-запуском, скрытый разговор, системный агент.
- [src_application_subagent_tasks](arch/src_application_subagent_tasks.md) — durable async-саб-агенты: задачи, скрытый запуск, доставка результата, sandbox task scope и уведомления.
- [src_application_runs](arch/src_application_runs.md) — durable run core, worker, отмена, Q1, TTL proposals, очередь фоновых квот.
- [src_application_conversations](arch/src_application_conversations.md) — state/snapshot разговора, курсорная пагинация, read-модель.
- [src_application_tasks](arch/src_application_tasks.md) — durable task core: claim/lease, два режима владения.
- [src_application_triggers](arch/src_application_triggers.md) — пользовательские триггеры: cron/interval/event, квота, unattended HITL, `pg_notify`, входящие webhook-события.
- [worker_instances](arch/worker_instances.md) — один run-worker по умолчанию, multi-instance по флагу, locks.
- [deployment](arch/deployment.md) — образы, PgBouncer, TLS, роли БД, бэкапы, нагрузка и приёмка.
- [src_application_memory](arch/src_application_memory.md) — файловая память в S3 и control plane в PostgreSQL: ревизии, inbox, куратор, пользовательские скиллы и предложения куратора скиллов.
- [src_application_hitl](arch/src_application_hitl.md) — журнал операций, proposals/decisions, resume.
- [src_infrastructure_agent_runtime](arch/src_infrastructure_agent_runtime.md) — `RegistryRunExecutor`, бюджеты, goal-predicate.
- [src_infrastructure_observability](arch/src_infrastructure_observability.md) — SPI backend'ов наблюдаемости, OTLP, Phoenix/Langfuse/MLflow/Opik, generic feedback и legacy Phoenix.
- [src_infrastructure](arch/src_infrastructure.md) — `config`, `logging`, `masking`, `http`, `search`, `llm`, `mcp`, `screening`, `sandbox`, `storage`, `support`, `persistence`.
- [src_infrastructure_persistence](arch/src_infrastructure_persistence.md) — durable-хранилище, история разговоров, control plane памяти и retention.
- [src_infrastructure_sandbox](arch/src_infrastructure_sandbox.md) — опциональный sandbox-workspace (Docker/E2B), VFS fallback и скиллы.
- [src_infrastructure_storage](arch/src_infrastructure_storage.md) — приватный S3: память, skills, inbox, product и исходные файлы с заявленным TTL 3 дня (sweeper пока не реализован), fail-closed, restore.
- [src_infrastructure_search](arch/src_infrastructure_search.md) — один инструмент веб-поиска, Exa/ddgs, квота.
- [src_infrastructure_llm](arch/src_infrastructure_llm.md) — пользовательские LLM-провайдеры, каталог провайдеров и ключ в Secret Vault.
- [src_infrastructure_speech](arch/src_infrastructure_speech.md) — локальный STT голосового ввода (faster-whisper, int8 на CPU).
- [screening](arch/screening.md) — pre-filter вызовов инструментов: порты, режимы `shadow`/`enforce`, egress и фазы.
- [decision_models](arch/decision_models.md) — типизированный decision-model слой: router fail-open, auto mode fail-closed, gearshift/steer triage/fork advisor/autonomy, TypeSafe/OpenAI/Google, флаги и kill switch.
- [src_ui_reflex](arch/src_ui_reflex.md) — чат, история, HITL, activity redesign, фоновые задачи, вложения, Plotly, инспектор из трёх вкладок, остановка, guard клиента, запуск UI + worker.
- [src_ui_reflex_i18n](arch/src_ui_reflex_i18n.md) — локализация RU/EN: каталоги, `t()`, даты, ошибки.
- [config](arch/config.md) — классы `BaseAppConfig`, файлы `config/*.toml`, приоритет источников.
- [lint_policy](arch/lint_policy.md) — подавления ruff `PLC0415`/`S608`, область проверки блоков `#` и политика L1/L2/L3 `observability_lint`.
- [module_size](arch/module_size.md) — порог 1000 строк, паттерны распила монолитов, потолки долга и CI-гейт `module_size.py --check`.
- [devtools_agent](arch/devtools_agent.md) — read-only dev-toolkit: `doctor`, `check`, `run diagnose/bundle`.
- [devtools_bench](arch/devtools_bench.md) — локальный benchmark-контур: загрузка наборов в `.bench/`, отчёты/статистика/dev-UI, Phoenix OTLP-sink.

## audit

Единая точка входа — [audit/README](audit/README.md): индекс текущих срезов,
статусы исправлений (отдельные `*_remediation.md`) и история закрытых аудитов (git).
Здесь список не дублируется, чтобы реестр не расходился с `docs/audit/`.

## plans

- [plan](plans/plan.md) — единственный источник открытых задач, долгов и операционных заметок.
- [adr_async_subagents](plans/adr_async_subagents.md) — ADR durable async-делегирования саб-агентов через `app.runs`: контекст, решение D, последствия и сверка с деревом.
- [goal_contract](plans/goal_contract.md) — спека `AgentGoal`: домен, выпуск, прогресс, `goal.ready` и экран реализованы; открыты фоновая проверка доступа, `paused(profile_changed)`, хук `artifact_removed`, отдельное удаление цели, e2e и вопрос `goals_enabled`.
- [notifications](plans/notifications.md) — уведомления в шапке: колокольчик, счётчик, список, read-model и производители (`goal.ready`, `memory.updated`, `skill.*`, `trigger.*`) реализованы; открыты e2e-приёмка на стенде, UX-NOTIF-010 (удаление артефакта) и проверки RU/EN/375px/a11y.
- [adr_db_001](plans/adr_db_001.md) — ADR по архитектуре PostgreSQL: нагрузка, фазы, риски.
- [adr_pii_encryption](plans/adr_pii_encryption.md) — ADR по PII at rest: threat model, слои, ключи.

## Как поддерживать

- Меняешь пакет/контракт/конфиг/тесты — в том же изменении правь профильный
  `.md` и этот реестр.
- Устаревший документ удаляется, а не «консервируется»: история есть в git.
- Один факт живёт в одном месте; остальные документы ссылаются, а не копируют.
- Для новых сущностей используй имя по правилу пути; папку `utils` не создавай.
- README в каталоге кода заводится только у самостоятельного пакета — со своим
  манифестом, гейтом и владельцем (`devtools/agent`). У `src/*`, `db/`, `tests/`
  точка входа — `AGENTS.md` плюс профильный `arch`-документ: второй README там
  означал бы два описания одного устройства и неизбежный дрейф.
