# План и рабочий контекст

> Единственный источник открытых задач, долгов, тестового контура, операционных
> заметок и ручных чек-листов. История решений и закрытые аудиты — в git; здесь
> только то, что нужно для следующей работы.

## Текущее состояние

Работает: durable run-core (worker, lease/heartbeat, журнал событий, отмена,
resume после HITL), файловая память S3 (opt-in, куратор и пользовательские
скиллы), пользовательские MCP-коннекторы, workspace
(«Сегодня», чат, история, цели, исследования, память, подключения, настройки),
цели, уведомления, веб-поиск и голосовой ввод, citations из памяти с Evidence
Drawer (`GET /api/v1/citations/detail`), HITL 2.0 (причина отклонения,
история решений и квитанции), переписывание последней реплики в новую ветку,
черновики по разговорам и постоянная колонка истории на широких экранах.
Durable async-саб-агенты (`app.subagent_tasks`/`app.subagent_task_inputs`,
фоновые задачи с доставкой результата и continuation, sandbox task scope и
квоты), generic pre-action review до HITL, ручное сжатие `/compact [focus]` и
инспектор контекста, activity redesign, вложения чата (`composer_attach`),
автоматизации/входящие webhooks, Plotly-графики и memory-only citations
составляют текущий платформенный контур; синхронное делегирование удалено.
Prebuilt-фронтенд с manifest свежести используется `make up`/E2E; Docker и
`make reflex-run` остаются на legacy `reflex run --env prod`. Прикладные домены
исходного продукта, не входящие в платформу, удалены при выносе движка —
[ADR-0001](../adr/0001-engine-extraction.md); остатки их документации удалены
вместе с кодом.

Secret Vault хранит ключи пользовательских LLM/MCP зашифрованными
(AES-256-GCM, KEK из окружения), а `app.run_inputs.secret_refs` — durable-снимок
непрозрачных ссылок для accept/resume. Пользовательские триггеры, куратор
скиллов, fork/steer/gearshift/autonomy и нейтральная наблюдаемость добавлены
флагами по умолчанию выключенными; детали и остатки — ниже и в
`docs/arch/`.

Контракты и инварианты подсистем — `docs/arch/` (маршруты — `docs/README.md`);
состав гейтов и команды — `AGENTS.md` §1 и `Makefile`; ниже — только открытые
задачи, решения и операционные заметки. Индекс срезов аудита и статусы
исправлений — [audit/README](../audit/README.md),
[quality_remediation](../audit/2026_12_quality_remediation.md),
[observability_remediation](../audit/observability_remediation.md) и
[2026_11_global_audit_remediation](../audit/2026_11_global_audit_remediation.md):
закрытые волны и O1–O5 не дублируются, открытые технические остатки — ниже,
owner-решения — в разделе «Отложено по решению».
Операционно: `agent-doctor` предупреждает об устаревшем git-индексе
(`git:index`, `warn`) — перед коммитом разряди
`git diff --cached HEAD --ignore-space-at-eol` до пустоты.

Python 3.14.10 — единственный поддерживаемый интерпретатор
(`requires-python >=3.14,<3.15`): runtime, Docker, `devtools/agent` и все
10 CI job-ов (`gate`, `ty`, `devtools-agent`, `coverage`, `db-gate`,
`coverage-db`, `restore-drill`, `browser-acceptance`, `audit`, `schema`) идут
на 3.14.10; отдельной 3.12-ноги нет. `uv` 0.14.0 (`uv sync --locked`);
ruff 0.17.8 (target `py314`, расширен на `RSE/ISC/PTH/G`); type-check —
`ty 1.5.0` strict full-scope (`src tests scripts devtools/audit` и отдельный
`devtools/agent`), обязательный blocking; `mypy`/`typings/`/`ty-baseline.json`
удалены. Стек по `uv.lock`: Reflex 0.12.1, langchain 1.7.0, langchain-core
1.9.5, langgraph 1.3.5, deepagents 0.7.53, langchain-openai 1.8.11,
`arize-phoenix-otel` 0.17.4; Phoenix v23.2.0 (`arize-phoenix==23.2.0` ставится
отдельно для локального `autostart`). Политика размера модулей —
1000 строк (`scripts/quality/module_size.py --check`, `MONOLITHS` пуст).

## Решение: durable async-саб-агенты и generic-контур

В платформе реализован generic-контур с durable async-саб-агентами без
продуктовых доменов и экранов:

- **Durable async-саб-агенты.** `AsyncSubAgentSpec`/`DurableSubAgentMiddleware`,
  `application/subagent_tasks/**`, `domain/subagent_task.py`,
  persistence `subagent_tasks/**` (PostgreSQL-репозиторий и checkpoint-адаптер),
  `bootstrap/factories/subagent_tasks.py`, `SubagentTasksConfig`
  (`SUBAGENT_TASKS_*`), миграция `357_subagent_tasks` (после
  `355_message_metadata`): `app.subagent_tasks`/`app.subagent_task_inputs`,
  CHECK `conversations_kind`/`runs_execution_class`/`notifications_*`;
  `db/catalog.toml`, `account_data_registry` и seed удаления аккаунта
  обновлены; `app.subagent_tasks`/`app.subagent_task_inputs` описаны в
  `security.md` и `src_infrastructure_persistence.md`. Контракт —
  [ADR](adr_async_subagents.md), [спецификация](../arch/src_application_subagent_tasks.md).
- **Удаление sync-делегирования.** Удалены `agents/subagents.py`,
  `delegation_events.py`, `middlewares/subagents.py`, `SubAgentSpec`,
  `DelegationSection`, `subagent_mode`, `general_purpose_subagent`,
  `subagent_capabilities`/`subagent_recursion_limit`/`max_subagent_depth`,
  `[subagent_prompts]` и sync-ветки `factory`/`registry`/bootstrap/wrappers.
  `HarnessProfile` всегда выключает `general_purpose_subagent`; contract-тест
  `tests/contract/test_sync_subagents_disabled.py` фиксирует отсутствие
  `task`/`task_*`. Legacy `delegation.*`, `origin_subagent` и чтение старых
  журналов сохранены; `delegation.interrupt` переведён в `reserved` без
  producer.
- **Pre-action review и context/compaction.** Generic
  `PreActionReviewMiddleware`/`PreActionReviewerSpec` в `awrap_model_call` до
  HITL с изолированным ревьюером, `ReviewReport`, привязкой вердикта к
  `tool_call_id`/отпечатку и `evidence.review`; платформенные спеки ревьюера по
  умолчанию не подключают. Ручное сжатие `/compact [focus]`, безопасная граница,
  `UsageLedger.latest_context`, `run.terminal.context` и инспектор из трёх
  вкладок (план с RU `plan_progress`, действия, параметры/контекст).
- **UI/API и контент.** Activity redesign (безопасные превью, `<details>`,
  выборка 3 строк, live-region), док фоновых задач и `background_tasks` во
  view, вложения черновика (generic `txt/md/csv/docx/pdf`, `composer_attach=on`),
  входящие webhooks и секция автоматизаций, Plotly fenced charts, SSE
  `GET /runs/{id}/stream`, sharing flag, `Scenario`/секции Today; citations
  остаются memory-only, share не раскрывает metadata/citations.
- **Sandbox hardening и MCP.** Docker/E2B posture, TTL/квоты, `task_scope`/
  `workspace_guard`, readiness/CLI `sandbox_ops.py`, fail-closed production;
  MCP pass-by-reference для больших read-only ответов (`MCPResultStore`,
  process-local TTL/лимиты).
- **Проверки.** Воркерами выполнены scoped unit/contract/docs-registry и
  типизация; финальные `make check`, отдельная PostgreSQL-БД, E2E и CI —
  задачи оркестратора после интеграции `OPEN`.
- **Открытые остатки.** Production-готовность sandbox остаётся
  fail-closed (нужны выделенный rootless/remote daemon, OCI runtime с изоляцией
  ядра, квота диска volume и решение по E2B); live-паритет async-делегирования
  и quality pre-action review требуют прогона на живом провайдере; вложения
  поддерживают только текстовые/документные форматы (vision-путь не
  подтверждён); визуальные E2E-baselines переснимаются на платформенном UI
  отдельным прогоном.

## Решения 2026-12-28: синк Sisyphus W0–W7 (generic-возможности)

В платформе реализованы только платформенные части волны W0–W7 и
security/perf-улучшения; продуктовые экраны, сущности и модули исключены
правилами `devtools/sync/sync_rules.toml`. Закрыто и зафиксировано в
коде/тестах/доках:

- **Prebuilt-фронтенд и manifest (P0-2).** `runtime/prebuilt.py`: content-
  fingerprint явных frontend-входов (`src/ui_reflex/**`, `assets/**`,
  `rxconfig.py`, `config/ui.toml`, `config/i18n/*.toml`, UI-конфиг, lockfiles,
  версия Reflex и build-влияющие env/порты), manifest
  `.web/.sisyphus-ui-build.json`, file lock `.web/.sisyphus-ui-build.lock`,
  `ensure_build` с одним retry на prerender `ECONNRESET`. `run.py` получил
  `--build-only`/`--prebuilt` (legacy `reflex run --env prod` сохранён);
  `make ui-build` — полная prod-сборка, `make reflex-compile` — только
  Python-компиляция; `make up`/E2E запускают UI в `--prebuilt`. Force —
  `SISYPHUS_UI_REBUILD=1`/`SISYPHUS_E2E_REBUILD=1`. Docker остаётся legacy
  (backend-only prebuilt-образ — backlog).
- **E2E-процессы и изолированная БД (P0-1/P0-3/P1-1).** `tests/e2e/_harness.py`:
  session-lock `.ui_tests/e2e.lock` (PID/start-time/host/port/DB; живой чужой
  lock не удаляется, порт не убивается), остановка только своего дерева,
  логи `.ui_tests/e2e-server.log`/`e2e-worker.log`, failure-артефакты
  `.ui_tests/failures/<nodeid>/` (screenshot + `meta.json` без cookies/DSN),
  `open_page`/`open_two_pages` context managers. `scripts/dev/e2e_db.py` +
  `e2e_runner.py`: только `SISYPHUS_E2E_DATABASE_URL` или `SISYPHUS_E2E_ADMIN_URL`
  (создание `sisyphus_e2e_<pid>_<hex>`, release, drop в `finally`), guard
  отвергает dev-БД, дочерние UI/worker получают только target DSN; без env
  pytest пропускает E2E (с `--require-ui` — fail). `make test-ui TARGET=...`
  идёт через runner; CI `browser-acceptance` создаёт/релизит/удаляет отдельную
  `sisyphus_e2e`, запускает E2E с `-m "not visual"`, JUnit и `--durations=50`.
- **W6 Citations / Evidence Drawer (memory-only).** Закрытый контракт
  `CitationPayload` (`kind=memory`, `ref=memory:<path>@rev<N>`, `status`),
  run-scoped ledger только из успешных результатов `search_memory`,
  owner-scoped резолвер с батчевым кэшем, атомарный timeout 5 с, лимит 32
  кандидата и 8 citations на сообщение, граница хода по серверному маркеру
  `sisyphus:turn:<run_id>`/`turn_prompt`, forged `ToolMessage` отсекаются,
  `degraded` с непустым текстом citations сохраняет, worker пишет
  `metadata.citations` текущей попытки. UI: чипы источников, controlled
  Evidence Drawer (loading/ошибка/3 статуса, plain-text excerpt, focus/Escape/
  outside, transient без localStorage), share citations не раскрывает.
  HTTP: `GET /api/v1/citations/detail` (principal-only, 401/422/no-store,
  чужой/неизвестный источник — `200 unavailable`). Продуктовые виды/digest-
  резолверы исключены.
- **W3 HITL 2.0.** Причина отказа `comment` (≤2000) сохраняется в
  `app.decisions`, доходит до модели как `reject.message`, worker строго
  проверяет `resume_payload` (`failed(runtime_contract)` до исполнителя).
  Owner-scoped история решений (`ListDecisionHistoryQuery`) и чтение решений
  для квитанций (`GetProposalDecisionsQuery`); квитанция показывает причину
  отказа/отметку правки. Миграция `354_hitl_edited_after_text` добавляет
  `comment`/`edited_after_text` и CHECK; поле `edited_after_text` остаётся в
  DTO/схеме, но платформенные виды его не принимают, UI-формы правки текста
  нет.
- **W1 UX.** Черновики по разговорам, переписывание последней реплики
  (`rewrite_last` в `StartForkedTurnUseCase`: новая ветка, проверки
  `rewrite_unchanged`/`rewrite_ambiguous`/`rewrite_not_last`/
  `rewrite_stale_target`, advisory-lock источника), постоянная колонка истории
  (260 px от `105em`, ниже — drawer), humanize заголовков шагов и полный след
  запуска с ленивой догрузкой `GetRunSnapshotQuery`, доступное имя summary,
  markdown-списки/код-копирование, подсказки queue/steer/stop, контекстный
  вход в поддержку, «Сообщить о проблеме» у терминального запуска.
- **W7 LISTEN/NOTIFY.** Эмиссия и UI-слушатель включены в поставке
  (`LISTEN_NOTIFY_ENABLED=true` в `environment/.env.local.sample`/`.env.prod`)
  после локального замера на временном клоне dev-БД; class default остаётся
  `false`, без DSN/секрета — честный `degraded` и polling fallback. Команды
  замера — `scripts/load/phase4_load_probe.py` и `listen_notify_probe.py`;
  критерий `notify→wake p95 <= 1000 мс` при 50 подписках — локальный
  тестовый, не production-порог; production-подтверждение требует
  production-метрик. Метрика и устройство — [src_ui_reflex](../arch/src_ui_reflex.md).
- **Security/perf среза.** Guarded sync/async HTTP-транспорты пользовательских
  LLM (`follow_redirects=false`, `trust_env=false`, metadata/link-local
  запрещены всегда), задача субагента в
  `<delegated_task trust_level="untrusted_data">` с `call_id` в
  `delegation.interrupt`, speech admission gate (1 слот, быстрый `429`),
  Secret Vault ≥12 символов и согласованный redactor, `display_hint` 2+2 для
  ≥16; citations — общий `_VerifyCache`/`verify_many`, память — счётчик inbox
  без S3 и однократное чтение state/revision, LISTEN — кэш каналов и
  `sync_event`, route-level split UI-страниц, миграция
  `355_message_metadata` (`app.messages.metadata` с `citations`).
- **Backlog/решения владельца:** prebuilt Docker runtime, `get_app_container()`
  и `container: Any`, зеркало `ChatView`, observability-предупреждения L2/L3,
  axe/visual baselines/клиентская телеметрия (решение 2026-12-26 — не в этой
  волне), PII-шифрование, OIDC/`/_upload`, DLP, retention share, throttle
  IP/principal, SHA-пины GitHub Actions, DNS pinning.

Контракты и инварианты подсистем — `docs/arch/` (маршруты — `docs/README.md`);
состав гейтов и команды — `AGENTS.md` §1 и `Makefile`; ниже — только открытые
задачи, решения и операционные заметки.

## Открытые задачи

### Синк 2026-12-26: generic-подсистемы (флаги по умолчанию выключены)

- **Secret Vault и `secret_refs`.** Реализованы шифрованный `app.user_secrets`
  (AES-256-GCM, KEK версиями из env), ссылки `app.run_inputs.secret_refs`,
  redaction/egress-guard и ops-ротация `scripts/ops/rotate_secrets_kek.py`.
  Открыто: внешний KMS/escrow KEK, ротация без простоя и production-проверка
  восстановления из бэкапа при наличии KEK.
- **Триггеры и `LISTEN/NOTIFY`.** Пользовательские cron/interval/event-триггеры
  (`app.user_triggers`/`app.trigger_runs`) исполняет планировщик в memory-lock
  22; `pg_notify`-эмиссия и UI-слушатель включены в поставке после локального
  W7-замера (`LISTEN_NOTIFY_ENABLED=true` в sample/prod, class default `false`),
  с polling fallback. Открыто: production-подтверждение по метрикам и регламент
  секрета/DSN слушателя.
- **Наблюдаемость.** `ObservabilityConfig` выбирает backend
  `phoenix`/`langfuse`/`mlflow`/`opik`; legacy `PHOENIX_*` совместим.
  Открыто: production-приёмка альтернативных backend'ов, feedback для
  MLflow/Opik (выключен до подтверждения маппинга `trace_id`) и единый
  operator-runbook по CA/секретам для каждого backend'а.
- **Куратор скиллов.** Backend-предложения, ручной запуск и auto-mode
  (fail-closed, требует decision models) реализованы; флаги по умолчанию
  выключены. Открыто: production-наблюдение за качеством предложений и лимиты
  авто-применений на реальных данных.
- **Fork/steer/gearshift/autonomy.** `SmartSteerTriage`,
  `SpeculativeFork`/`ForkAdvisor`, `CognitiveGearshift` и `AdaptiveAutonomy`
  подключены под независимыми флагами decision models; `SpendLimitsConfig` —
  декларация без enforcement. Открыто: production-замеры, один доменный
  валидатор выбора модели и решение по enforcement spend-лимитов.
- **Restore drill и фиче-флаги.** Порядок `restore → release → replay → verify`
  закреплён; новые таблицы входят в каталог/удаление аккаунта. Открыто:
  прогон артефакта прошлой сборки и production-объёма, плюс ревизия флагов
  перед включением по умолчанию.

### P1 — надёжность агента

- **Read goal-predicate.** `completed` ставится, даже если запрошенные данные не
  найдены. Проверять артефакт/состояние среды перед финалом; при провале —
  `degraded` или повтор в бюджете.
- **Reconcile `unknown_outcome`.** Неизвестный статус write-операции сверять с
  `app.operations` до повтора; повторная мутация запрещена до подтверждения.
- **Prompt management + LLM-eval.** Версия шаблона привязана к живому спану
  (`prompt.name`/`prompt.version`) и `log_context` (`prompt_name`/
  `prompt_version`) через `prompt_trace_context`; остаётся ручной/
  полуавтоматический прогон success/partial, violations, tokens, cost.
- **Default-FAIL проверка результата.** Критерий считается выполненным только
  при предъявленном основании: артефакт, цитата, состояние среды. До этого —
  `false`, а не «модель сказала, что готово». Для подтверждаемых инструментов
  default-FAIL частично закрыт evidence/ревьюером, для read-целей механики нет
  (B-15).

### P1 — итоги аудита качества 2026-12 (волны 1–3 закрыты, сверка 2026-12-15)

Срезы и remediation-статусы — [audit/README](../audit/README.md), статусы
исправлений с regression-доказательствами —
[quality_remediation](../audit/2026_12_quality_remediation.md). Закрыто в
волне 1 (коммиты `01602a8`, `629b282`, `aadf08f`, `132b013`): journal-окно
write-операций (UoW+savepoint, fault-injection на живой PG); дедуп кандидатов
памяти (`run_id` как `source_segment_id`); инъекция `side_effect_tools`
сохраняется при финальной регистрации спек; `TOOL_CRITICALITY` полон; список
HITL-исключений контрактно закрыт; O1/O2/O3/O4; steer_limit regression.
Волна 2 (2026-12-07, `d9d646e`/`ceac386`/`d024ac7`/`c2b0ed0`) закрыла их
все: batch-чтения HITL/MCP, счётный round-trip `list_claimable`, поля
наблюдаемости (`worker_id`/`attempt` в граничном логе, `tool_name`/`run_id`
в envelope, `user_id` в разделах и INFO входа-выхода), NULL-контракт занятого
advisory-lock, regression окна reconcile — статусы с доказательствами в
[quality_remediation](../audit/2026_12_quality_remediation.md). Волна 3
(2026-12-07, `080362f`/`5695652`) закрыла и их: advisory-ключи 010/030
разведены (030 → 16–19), NULL-контракт един для 010/030/050; `list_claimable`
прикрыт EXPLAIN-стражем поверх round-trip-теста; logout при сбое `resolve`
покрыт тестом (503, cookie не сбрасывается). Технических кандидатов не
осталось; открыты только owner-решения — разделы 7/9 срезов (без решения
владельца не закрываются).

### P1 — остатки remediation мета-аудита

Волны 1–11 закрыты; открытые пункты и триггеры перечислены ниже, полная
история мета-аудита — в git.
In-process паритет A5-1…A5-7/A5-10 закрыт удалением ветки: исполнение только
worker'ом, а без PostgreSQL ход отклоняется fail-closed (тест
`tests/unit/test_run_execution_fallback.py`). Открыто, с триггером:

- **A3-9.** Retention бэкапов (30 дней, `SISYPHUS_BACKUP_RETENTION_DAYS`),
  runbook и исполненный restore drill зафиксированы в
  [deployment](../arch/deployment.md). Drill 2026-12-06 (аудит качества):
  seed 50 → backup → restore → release → replay → проверки — PASS, RTO
  9.46 с; локально обязателен `SISYPHUS_PG_CLIENT_CONTAINER` (WSL-клиент
  новее сервера; формулировка deployment.md уточнена, `132b013` — drill без
  knob падает, а не «шумит»). Осталось: повтор на реальном
  production-объёме/отдельном хосте — DoD релиза.

### P1 — наблюдаемость: остаток (сверка 2026-12-21)

Срезы и статусы — [observability_audit](../audit/2026_12_observability_audit.md)
и [observability_remediation](../audit/observability_remediation.md); закрытые
O1–O5, волны remediation, O-04/O-06/O-09/O-10, HITL-логи, workspace-логи,
prompt trace и L1/L2/L3 lint не дублируются (история в git). Подтверждено по
коду: `AcceptTurnUseCase` обёрнут в `trace_context` (`phase='accept'`, wiring
`factories/runs.py`), accept-логи идут в `log_context`; `auth/routes.py`
привязывает `log_context` для login/register/logout/transcribe; `executor.py`
пишет `run.status`; `stream_helpers.py` принимает `run_id`/`user_id` и
атрибуты `run.queue_wait_ms`/`run.checkpoint_ms`; `run_span_context` пишет их из
metadata; `RunMetrics`/`app.run_metrics` получили `claim_latency_ms`,
`finalize_ms`, `checkpoint_bytes` (миграция `272_run_metrics_timing`, общий SQL
`run_metrics_sql.py`); `/readyz` в worker-режиме проверяет worker-контур
(advisory lock `72401,21`, просроченные lease, очередь/возраст). Линтер
различает L1 (error) и L2/L3 (warning), импортированные логирующие helper'ы и
контрольный поток/`contextlib.suppress`.

Открыто:

- **O-01/O-03/O-05 (частично).** End-to-end трейса accept→claim→execute→
  finalize→UI нет: спаны UI decide/cancel и отдельный спан `run.finalize` не
  добавлены; worker пока не передаёт `queue_wait_ms`/`checkpoint_ms` в
  metadata/metrics спана (реально пишется `run.status`).
- **O-02 (остаток).** `checkpoint_ms` в `app.run_metrics` остаётся `NULL`:
  замер записи checkpoint не подключён.
- **O-07.** Клиентской телеметрии (console/page errors) в backend нет —
  решение владельца.
- **O-08.** Высокий WARNING-поток без rate-limit/дедупликации — решение
  владельца.

### P1 — J1–J5 и U1/J1–J9: закрыто

J1–J5 и U1/J1–J9 закрыты (2026-12-15; история — в git). Остаток: предусловие
стенда — активные ключи провайдера и `REFLEX_SECRET_KEY` в
`environment/.env.prod`; `tests/e2e/_capture_ui.py` остаётся ручным helper.
По триггерам, не сейчас: durable-экспорт в worker (нагрузка на экспорты),
deletion ledger во внешний immutable-контур (multi-node), HA UI
(масштабирование); single-replica UI — принятое ограничение
(`docs/arch/worker_instances.md`, фаза 4 DB-плана).

### P1 — приёмка arch_audit: J1–J5 закрыто

J1–J5 (memory-observability, storage-compensation, ingest-threading,
prod-like-ops, browser-reuse) исполнены и приняты 2026-11-24; история — в git.
Остаток по триггерам: deletion ledger во внешний immutable-контур (multi-node),
HA UI (масштабирование). Single-replica UI — принятое ограничение, а не P0
(`docs/arch/worker_instances.md`, Фаза 4 DB-плана).

### P2 — инфраструктура и качество

- **Production-auth.** Базовая локальная session (`app.users`/`app.sessions`,
  scrypt, opaque HttpOnly-cookie, CSRF-барьер, negative-тесты). Нужен
  OIDC+PKCE/BFF или AuthPlugin и внешний TLS/reverse proxy. Туда же CSP
  (Report-Only → enforce), MFA/passkeys для привилегированных и метрика
  revocation latency.
- **Отключение аккаунта — только CLI.** `python -m src.bootstrap.entrypoints.disable_user
  --user-id <id>` пишет `disabled_at` и отзывает сессии одной транзакцией;
  `SessionAuthService.authenticate`/`resolve` отклоняют выключенного пользователя.
  Административной поверхности в UI нет — это принятое ограничение.
- **Production-инфраструктура.** Образы и prod-like compose готовы; остались
  managed PostgreSQL/PITR, egress-политики и отдельный migrator-кластер —
  см. [deployment](../arch/deployment.md).
- **Публичный `SpanExporter`.** Исправлено: `MaskingSpanExporter` оборачивает
  реальный экспортёр и создаёт новые `ReadableSpan`/`Event`/`Link`/`Status` без
  мутации `_immutable`/`status._description` (`8760350`). Для `BatchSpanProcessor`
  wiring всё ещё использует `_batch_processor._exporter` — публичного setter'а
  в OTel нет.
- **`excluded_tools` без рестарта.** `deepagents` объединяет множества при
  перерегистрации. Исправлено: после merge `excluded_tools` заменяется на новый
  набор (и `excluded_middleware`) по fingerprint, поэтому снятие исключения
  применяется без рестарта; regression-тесты — `test_registered_profile_removes_*`.
  Для уже собранных графов нужен `AgentRegistry.clear_cache()`, для конфига —
  `HarnessConfig.reload()`; автоматического hot-reload нет.
- **Mutation scope / UI coverage.** Baseline измерен, порог не вводится; scope
  ограничен `run_policy.py`. Расширение — отдельное решение.
- **Multi-worker.** Цель beta — 20 одновременных пользователей с несколькими
  задачами у каждого. Один процесс исполняет до
  `SISYPHUS_WORKER_MAX_CONCURRENT_RUNS` запусков одновременно; fencing по
  `attempt` проверяется на журнале, heartbeat и финале, SIGTERM ждёт активные
  `drain_timeout`. Второй run-worker разрешается флагом
  `SISYPHUS_WORKER_ALLOW_MULTIPLE=true`; memory-worker всегда один, со своим
  lock'ом и атомарным `try_mark_running` — ключи, роли и fencing описаны в
  [worker_instances](../arch/worker_instances.md). Fencing двух worker'ов проверен
  на живом PostgreSQL: `tests/integration/test_two_worker_fencing.py` — Barrier
  claim выигрывает ровно один worker, takeover даёт `attempt+1`, stale
  event/final отклоняются, терминальное событие одно. Остаётся
  production-приёмка: включить `SISYPHUS_WORKER_ALLOW_MULTIPLE=true` на стенде с
  реальным PostgreSQL и PgBouncer, снять замер очереди и латентности и
  зафиксировать порог «двух worker'ов хватает» до beta.
- **`db-verify` и синтаксис SQL.** Офлайн-парсинг `db/` через `sqlglot` подключён
  (`scripts/db/sql_syntax.py`, `db_manager.sh verify-sql`); PL/pgSQL и
  неподдерживаемые DDL-конструкции парсер видит как `Command`, поэтому их
  семантику по-прежнему доказывает применение к живой БД (CI job `schema` +
  `test_sql_syntax.py`).
- **N+1 на чтении — закрыт.** Батчевые порты `get_many`, `list_by_runs`,
  `expire_pending_many`, `list_run_ids_with_pending`, `get_decisions`,
  `list_tools_for_servers` покрыты unit/integration-тестами; resume-план,
  TTL-проход и workspace-чтения не делают N+1.
- **Границы арендатора.** Workspace остаётся личным: `user_id` — граница
  изоляции, `workspace_id` не вводится; shared-режима между пользователями нет,
  кроме read-only ссылки на разговор. Поэтому миграции `workspace_id` и
  membership не планируются.
- **Повтор `interrupted`.** Автоповтора `interrupted` нет; допускается одна
  checkpoint-resume попытка на сегмент (`reconcile_stale` → `checkpoint_resume`,
  HITL сбрасывает счётчик), после лимита — `interrupted`; повтор — новое
  действие пользователя.
- **Потеря финала при полной недоступности БД.** Наблюдаемость есть: ERROR-лог
  «финальный ответ не сохранён» с `run_id`. Durable-outbox не реализован;
  триггер — требование durable-сохранности финала; история аудита — в git.
- **`general_purpose_subagent` закрыт (2026-12-30).** Синхронное делегирование
  удалено: capability/harness-переключатель и `task`-саб-агент больше не
  существуют, `HarnessProfile` всегда собирается с
  `general_purpose_subagent.enabled=False`; contract-тест
  `tests/contract/test_sync_subagents_disabled.py` запрещает возврат sync API.
- **Структура `docs/`.** Два решения из аудита документации 2026-11-15: статус
  `docs/audit/*` (архив закрытых циклов или рабочий документ) и разделение
  `docs/arch/deployment.md` на контракт (топология, роли, TLS) и runbook
  (restore, probe, нагрузка). Три файла закрытого WP2.2 сведены в раздел
  «Фаза 2» этого плана и удалены; из реестра нужно убрать три записи. Критерий:
  реестр `docs/README.md` не содержит дублей и несуществующих файлов; runbook
  вынесен или явно признан частью контракта.

#### Beta-production: что осталось

- **Admission control:** лимит `SISYPHUS_MAX_ACTIVE_RUNS_PER_USER` (5) проверяется
  и в выборке `claimable`, и в атомарном `claim` с per-user
  `pg_advisory_xact_lock`; шестой запуск остаётся `accepted` («подготовка»),
  `max_pending` не ограничен.
- **Журнал операций:** расширять `app.operations` полями попытки/диспетчеризации,
  а не создавать второй `app.tool_operations` — иначе два источника истины для
  exactly-once write.
- **Memory-worker отдельно:** `make memory-worker` — отдельный процесс со своим
  advisory lock, `src.bootstrap.entrypoints.memory_worker` и `try_mark_running`
  для атомарного claim job'ов; ключи — [worker_instances](../arch/worker_instances.md).
  Run-worker больше не запускает extraction inline.
- **Credential grants** закрыты Secret Vault: ключи пользовательских LLM/MCP
  лежат зашифрованными в `app.user_secrets`, а запуск и resume несут
  непрозрачные `app.run_inputs.secret_refs`. Открытый остаток — внешний KMS
  (`KmsKekProvider` — заглушка) и процедура escrow/резервной копии KEK:
  потеря KEK означает потерю пользовательских секретов.
- **Шифрование PII и реестр хранения:** ADR
  [adr_pii_encryption](adr_pii_encryption.md) — proposed (2026-11-12). Решение:
  baseline (шифрование volume/snapshot/WAL/backup) + application-level envelope
  encryption для содержимого; per-user DEK. Целевой production-режим A (ключ
  вне БД, KMS), B (wrapped DEK в БД) — fallback для self-hosted. Настоящий
  crypto-shredding старых бэкапов возможен только в режиме A; режим B оставляет
  окно retention, а KMS pending-deletion добавляет своё окно. Первый срез —
  `app.messages.content` + `app.conversations.title`; память — после решения по
  поиску, checkpoints — обёрткой serde. Реализация не начата; открыты KMS,
  escrow и поиск памяти. При включённом режиме B новая `app.user_data_keys`
  требует записи в `db/catalog.toml`, путь удаления и contract-тест; в режиме A
  действует alias-конвенция KMS без таблицы.
- **Контейнеры и prod-like стенд:** образы `worker`/`memory-worker`/`migrate`/`ui`,
  PgBouncer, NGINX, Phoenix на PostgreSQL, TLS-прокси и release-роль готовы —
  топология, роли и приёмка в [deployment](../arch/deployment.md). Остались
  managed PostgreSQL/PITR, egress и отдельный migrator-кластер.
- **Restore drill и RPO/RTO.** Runbook, retention, целевые показатели
  (RPO ≤ 24 ч при ежедневном бэкапе, RTO ≤ 1 ч) и исполненные замеры (drill
  2026-11-12 и synthetic volume) — в [deployment](../arch/deployment.md). Drill
  автоматизирован: `scripts/db/restore_drill.py` (seed A/B → backup → restore в
  отдельную БД → release → replay → проверки), CI job `restore-drill` на
  одноразовых БД. Осталось повторить на реальных production-данных и отдельном
  хосте — DoD релиза; без записи production-drill «backup есть» не равно
  «восстановление проверено».
- **Апгрейд-путь БД в CI.** Путь «схема N-1 + данные → последняя миграция»
  покрыт `scripts/db/db_upgrade_smoke.py` в job `schema`. Путь «N-1 + данные →
  dump → restore → release → replay → smoke» покрыт job `restore-drill`
  (`--prepare` + `restore_drill.py`): локально 45 миграций N-1, dump 130 КБ,
  RTO 7.07 с. Осталось: прогнать артефакт именно прошлой сборки (а не N-1,
  собранный из текущих файлов) и проверить ломающую миграцию на production-
  объёме.
- **Совместимость версии приложения и схемы — закрыта** (сверка 2026-12-07):
  `/readyz` сверяет ledger миграций со сборкой (`routes.py:375-394`,
  `src/agent_core/persistence/schema_version.py:96-108`); regression —
  `tests/unit/ui_reflex/test_readyz_schema_version.py` и integration
  `tests/integration/test_schema_version.py`, зелёные в db-gate 2026-12-06
  (188 passed). Живое подтверждение: несовпадающая применённая миграция
  честно даёт 503.
- **Нагрузочный профиль:** prod-like `compose.loadtest.yml` +
  `scripts/load/load_executor.py`/`load_stand.py`; методика, зафиксированные
  значения и ограничения — в [deployment](../arch/deployment.md). Пересмотреть
  после замера с реальным LLM и pool wait. Runbook при cached-plan/частых
  переподготовках — PgBouncer-секция [deployment](../arch/deployment.md);
  capacity по LLM не заявлен.
- **Fair scheduling** (round-robin по пользователю) и `SKIP LOCKED` в claim —
  только если замеры покажут голодание; корректность уже держит атомарный
  `UPDATE`.
- **Dev-toolkit: приёмка remote Phoenix MCP.** Включать удалённый MCP только
  после отрицательного теста: мутации отклоняются сервером или правами, а не
  инструкцией клиенту. Плюс метрики пилота (ручные шаги до воспроизведения,
  доля задач с регрессией, конфликты окружения).
- **Аудит: остатки.** Закрытые I-04 (гонка `seq`) и I-08 (две схемы
  checkpoint) подтверждены тестами; `F-14` — закрыт (сверка 2026-12-07): в
  запуск идут только токены активных серверов с подтверждённым инструментом
  и ключ выбранного LLM-провайдера, regression
  `tests/unit/ui_reflex/test_llm_state_privacy.py:51-78`. Открыто: `X-03` —
  `/_upload` без аутентификации (подтверждён, закрывать на reverse proxy);
  `X-09` — replay жёстко берёт 1000 событий (подтверждён, UI-уровень без
  теста); `B-13` — план индекса глобального обхода pending-proposals не
  проверен.
- **Абляция harness-компонентов.** При смене модели проверять, нужен ли ещё
  каждый слой (budget warnings, `think`, ревьюер, компрессия): harness кодирует
  допущения о слабых местах модели, и эти допущения устаревают.

#### Релизный чек-лист: периметр Phoenix (A6-7)

Правило периметра, схема портов и пошаговая отрицательная LAN-проверка —
[security](../arch/security.md). Чек-лист выполняется до открытия внешнего
доступа; проверка с хоста Docker не считается.

- [ ] **Bind.** Локальный compose (`--profile observability`) показывает
      `host_ip: 127.0.0.1` для `6006`/`4317`; на prod-like Phoenix доступен на
      `127.0.0.1:16006`, а `phoenix-tls` не имеет `ports`.
- [ ] **Auth.** `PHOENIX_ENABLE_AUTH=false` только в локальном контуре;
      prod-like и production — `true` + `PHOENIX_API_KEY`, приложение
      экспортирует на `https://phoenix-tls:6006`.
- [ ] **Внешний доступ.** Наружу опубликован только TLS-прокси (`8443`);
      Phoenix напрямую из LAN не отвечает.
- [ ] **LAN-проверка с другого хоста.** `6006` и `4317` (на стенде также
      `16006`) не отвечают; `https://<host>:8443/healthz` возвращает `200`.
- [ ] **Запись результата.** Дата, хост-источник, стенд, проверенные порты и
      вердикт внесены в таблицу; при нарушении внешний доступ не открывается.
- [ ] **A6-7 закрыт.** Статус меняется только после записи результата.

| Дата | Стенд | Хост-источник | Проверенные порты | Результат |
|---|---|---|---|---|
| — | — | — | — | не выполнено: нужен второй хост |

#### Агентное ядро: что осталось

- **`build_declarative_subagents` удалён (2026-12-30)** вместе с sync-слоем;
  async-воркеры описываются `AsyncSubAgentSpec` и исполняются durable-запусками.
- **Prompt management — подключён.** `PromptRegistry` и
  `prompt_trace_context` используются сборкой агентов; версия md-шаблона
  попадает в спан (`prompt.name`/`prompt.version`) и `log_context`.
  Остаётся ручной/полуавтоматический LLM-eval промптов.

#### DB и SQL: что осталось

Исторические аудиты БД и SQL удалены; ниже — только решения, которые нельзя
потерять.

Открытые решения по контуру:

- **Версионирование maintenance — закрыто.** Repeatable-ledger
  `app.maintenance_migrations(path, checksum, applied_at, applied_count)`:
  неизменённые файлы пропускаются, изменённые переприменяются в одной
  транзакции с записью версии; runtime-роль читает ledger только read-only.
- **Метрика отставания retention — закрыта.** `060_retention_lag.sql` даёт
  read-only `maintenance.retention_lag()` (11 возрастных зон платформы,
  `checkpoints_threads`, `checkpoint_orphan_rows`); `db-cleanup` печатает
  `result=<N|lock_busy> duration_ms=<ms>`. Parity условий и фактического
  удаления на seeded данных проверяет `tests/integration/test_retention_parity.py`.
- **Владение пулом — закрыто.** Пул создаёт и закрывает
  `src/infrastructure/persistence/postgres_pool.py::open_postgres_pool`;
  LangGraph-checkpointer получает уже открытый пул через узкую зависимость и не
  управляет его lifecycle.
- **После beta (отложено осознанно):** Flyway spike, SQLAlchemy Core пилот на
  одном контексте, zero-downtime deploy. Решение не переезжать на ORM и условия
  пересмотра — [src_infrastructure_persistence](../arch/src_infrastructure_persistence.md).

Контекст, который нельзя потерять:

- **Retention чекпоинтов.** Тред удаляется целиком, только если он старше
  6 месяцев и у него нет `accepted`/`running`/`awaiting_decision`; тот же
  retention применяется при удалении разговора. Продолжение старого чата
  создаёт свежий чекпоинт и сохраняет тред. Терминальный тред теряет
  чекпоинты, но история остаётся в `app.messages`; пауза HITL сохраняется.
  `p_limit` считает thread'ы, а не группы `(thread_id, checkpoint_ns)` или
  строки, поэтому ручной вызов может удалить больше строк, чем лимит.
- **Миграция `run_metrics_status_check`.** На чужой БД применится только если
  в `app.run_metrics` уже нет не-терминальных статусов; перед деплоем проверить
  `SELECT DISTINCT status FROM app.run_metrics`.
- **Сжатие LangGraph.** `checkpoint_*` намеренно `STORAGE EXTERNAL` (приоритет
  доступа): `SET COMPRESSION lz4` для них — no-op, не включать без бенчмарка.
- **Партиционирование `app.run_events` (DB-7)** не включено: глобальный
  `UNIQUE(event_id)` и `PK(run_id, seq)` несовместимы с разбиением по времени —
  нужна отдельная таблица дедупликации и окно простоя.
- **FK-границы истории (DB-8/DB-9):** `app.messages.run_id`,
  `app.proposals.conversation_id/user_id` и `app.runs.conversation_id` без FK:
  история переживает purge запуска и разговора, но остаются «висячие» строки —
  это осознанно. Политика для runs (SET NULL/CASCADE/оставить) не выбрана.
- **`pg_cron` (DB-11)** не включён в compose по умолчанию: без расширения
  retention запускается вручную через `make db-cleanup`.
- **Очистка conversation и run.** `purge_inactive_conversations` пропускает
  разговоры с `accepted`/`running`/`awaiting_decision`; отдельного завершения
  run retention не делает.
- **`reconcile_stale`** удаляет входы терминальных runs только за последние
  7 дней; более старые ждут purge runs (180 дней).
- **`thread_id`:** закрыт инвариантом `thread_id == conversation_id` в
  `TurnPreparer` (`AcceptTurnUseCase`); `conversation_id` — глобальный PK,
  поэтому namespace по `user_id` не нужен. Старые данные с расхождением требуют
  отдельного аудита перед изменением контракта.
- **Advisory lock.** Retention-функции `010_retention.sql`,
  `030_versions_checkpoints.sql` и `050_notifications_retention.sql` при занятом
  ключе возвращают `NULL` (проход не выполнялся), а `0`/N — число удалённых
  строк; `make db-cleanup` печатает `result=<N|lock_busy> duration_ms=<ms>` и
  отличает занятый lock от «чистить нечего».
- **Операционный контур.** На чистой БД — `make.exe db-setup`; затем один раз
  `make.exe db-cleanup` для проверки функций. Без `pg_cron` retention работает
  только вручную. Bootstrap и миграции применяются по ledger
  `app.schema_migrations`: уже применённый файл проверяется по checksum, а
  изменённый требует новой миграции.
- **Аудит без FK.** `memory_workspace_events.revision_id`,
  `mcp_call_events.server_id` намеренно не связаны FK, чтобы аудит переживал
  удаление объекта; при отладке это даёт «висячие» идентификаторы.
- **Избыточные индексы.** Старые индексы `app.memories` удалены вместе с
  Memory v1 (`340_memory_v1_drop`); `memories_current_idx` в
  `273_redundant_indexes` — безопасный no-op для отсутствующего в платформе
  индекса.
- **Ссылки на разговор** не имеют retention отозванных строк: они живут до
  удаления разговора. Решить, нужен ли срок хранения аудита ссылок.

#### UI-конфигурация: что осталось

Тема, токены и геометрия — `config/ui.toml`; контракт классов и приоритет
источников — [config](../arch/config.md).

- **Runtime-поля `rx.Config`** (порты, `state_manager_mode`, transport,
  plugins/sitemap) остаются в `rxconfig.py`: у них отдельная граница применения
  и своя effective-валидация, в TOML они не переезжают.
- **Дизайн-система:** recipes (`primary_action`, `workspace_panel`, `diff_block`,
  `empty_state`), словарь UI-copy, responsive shell и breakpoints.
- **Stage E:** шкала TYPE и геометрия общих блоков вынесены в
  `config/ui.toml` (`LetterSpacing`, `LAYOUT`/`COMPONENTS`), компоненты и
  настройки распилены на секции-фасады; остаются проверки zoom/200%, узкого
  экрана и длинных HITL-карточек, сценарные usability-прогоны (reload,
  незавершённый batch, unknown-ответ). Visual regression/baselines решением
  2026-12-26 в текущую волну не входят.

#### Аудит UI: что осталось

Инженерные пункты выверки Reflex-слоя закрыты. Осталось продуктовое решение:

- **Внутренние идентификаторы.** В строке запуска видны `run_id` и `agent_id`;
  решить, показывать ли понятное имя агента вместо технических ключей.
- **Пароль в дельте.** Вход отправляет пароль через state-событие и повторно
  встраивает его в `rx.call_script`; без TLS/reverse proxy это открытый текст
  в websocket. Нужен клиентский POST без прохода через состояние — это смена
  контракта входа, а не локальная правка.

#### Framework-долг: Reflex computed vars (сверка 2026-12-28, Reflex 0.12.1)

- **`@rx.var(deps=[...])` как обход автоанализа зависимостей.**
  `RewriteMixin.rewriteable_run_id` (`src/ui_reflex/chat/rewrite.py`) вызывает
  helper `eligible_rewrite_run_id` вне getter, поэтому Reflex 0.12.1 не видит
  читаемые helper'ом поля и без явного `deps` не пересчитывает значение после
  хода. Список `deps` обязан совпадать с условиями helper'а; сейчас его
  покрывает regression-тест
  `tests/unit/ui_reflex/test_rewrite_ui.py::test_rewriteable_run_id_invalidates_when_eligibility_vars_change`.
  **Риск обновления Reflex:** будущая версия может изменить автоанализ или
  семантику `deps`, поэтому при апгрейде Reflex нужно проверить этот computed
  var: либо helper станет отслеживаться сам и обход можно убрать, либо список
  станет неполным/устаревшим и даст пропущенное обновление UI. Триггер
  пересмотра — обновление Reflex; до проверки не удалять и не расширять список
  без синхронной правки helper'а и теста.

#### Framework-аудит 2026-12-20: статус (сверка 2026-12-21)

Ранее отложенные пункты закрыты; закрытые позиции не считать открытым долгом.

- **Agent runtime.** `AgentRuntimeConfig.checkpoint_durability` (`async` по
  умолчанию, `sync`/`exit` явно) пробрасывается во все вызовы графа; ошибка
  записи checkpoint не даёт `completed`/`awaiting_decision`, а агенты с
  async-делегированием требуют `sync`. Run-scoped `UsageLedger` включает токены
  pre-action ревьюера в `run.terminal.usage`, `RunMetrics` и `max_total_tokens`,
  а `latest_context`/`run.terminal.context` хранит последнюю оценку контекста
  корневой модели. Async-воркеры — отдельные durable-запуски: их расход
  остаётся в метриках дочернего запуска и агрегируется по `root_run_id`; для
  стоимости ревьюера/воркеров с иным provider/model каркас per-model
  buckets/`price_hook` — WIP, токены учитываются.
- **Наблюдаемость.** UI поднимает tracing в lifespan (fail-open при
  `PHOENIX_REQUIRED=false`); accept-спан сохраняет W3C `traceparent` в
  `app.runs.trace_parent` (миграция `300`), worker-спаны `execute`/`finalize` —
  его дочерние с тем же `trace_id` (`run.claim` остаётся отдельным trace).
  Prod-like compose передаёт UI общий Phoenix endpoint/key/CA/проект с
  `PHOENIX_SERVICE_NAME=sisyphus-ui` и `PHOENIX_REQUIRED=false`. P3-находки
  маскирования закрыты; `MaskingSpanExporter` fail-closed маскирует resource
  attributes.
- **Конфигурация и БД.** Схема LangGraph зафиксирована константой `langgraph`
  (`PERSISTENCE_SCHEMA_NAME` удалён); in-memory fallback удалён из
  runtime/шаблона/доков (fail-closed bootstrap). Добавлен read-only
  `scripts/ops/schema_perf.py` для замера `EXPLAIN (ANALYZE, BUFFERS)` p50/p95;
  retention parity, `replay_deletions` на общем пуле, `python-dotenv` прямой
  зависимостью, docs/sample очищены; `RuntimeEnvConfig` вынес границу запуска
  (`SISYPHUS_*`) из прикладных конфигов.
- **Reflex UI.** Общий `blocks/proposals.py` для чата/«Сегодня»/«Проверки»/
  истории; единые surface/anchor/shortcut/theme/locale реестры,
  `docs/user/15-research.md`; удалены мёртвые i18n-ключи и роли токенов; один
  `og:image`; `SESSION_MAX_AGE` из TTL; CORS без `:3000`.
- **HTTP/ASGI.** Один `BodyLimitMiddleware` с политиками для `/auth`,
  `/api/v1`, `/_upload`, `/api/transcribe`; все HTTP-клиенты через
  `http_factory` (retrying/single_shot/guarded, `trust_env=False`);
  rate-limiter не вытесняет активные окна; порт 8913 — единая константа;
  raw-ASGI `_reject` заменён общим JSON-конвертом с i18n.
- **Внешний I/O.** Публичные веб-документы идут через общий `http_factory` с
  лимитами `HttpConfig` и единым `PublicWebPort`; speech-контракт
  (MIME/лимиты/коды/статусы) централизован.
- **MCP DNS-rebinding.** `UrlGuard` возвращает проверенные IP, MCP-транспорт
  подключается pinned backend к ним с сохранением Host/SNI/проверки
  сертификата; остаточный риск остаётся только у не-MCP клиентов (проверка DNS
  до соединения).


### Документация и контекст (сверка 2026-11-29)

- **F-6: дубли `AGENTS.md` ↔ skills ↔ `docs/`.** Сверка 2026-12-05: реестр
  `docs/audit/` сведён в [индекс](../audit/README.md) «текущие / статусы /
  архив», закрытый `pre_production_closure_plan.md` удалён (итоги уже в
  `deployment.md` и этом плане). Остаётся содержательное дублирование
  `src_ui_reflex.md` ↔ `src/ui_reflex/AGENTS.md` и локальных `.skills/*` ↔
  `AGENTS.md`: правила не удалены, переписать без потери контрактов — отдельная
  задача.

Ревью 2026-12 ([отчёт](../audit/2026_12_project_architecture_review.md))
зафиксировало структурный долг: `WorkspaceState`, `run_store_postgres`,
`create_app_container`, CI/Docker. Распилы `WorkspaceState`, UI-компонентов,
`projection/chat.py` и `run_repository_postgres.py`, 3.14-only CI и политика
`module_size` (1000 строк, `MONOLITHS` пуст) выполнены; остаток — не допускать
новых монолитов и при превышении порога дробить по паттернам
`docs/arch/module_size.md`.


### P3 — продуктовые срезы

- **Цели:** `Target`/`Workspace`, ограничения и приоритеты как сущности, UI.
  Первый срез — [goal_contract](goal_contract.md): домен, схема, сервис,
  выпуск дочернего запуска, привязка артефакта, прогресс по финалу,
  `goal.ready`, экран «Цели», цепочка шагов, расход в бюджете и сверка
  зависших целей реализованы. Осталось: фоновая проверка доступа.
- **Уведомления:** канал — колокольчик с выпадающим списком и счётчиком в шапке;
  контракт и критерии приёмки — [notifications](notifications.md). Read-model,
  PostgreSQL-таблица, retention и UI реализованы. Производители: `goal.ready`,
  `memory.updated`, `skill.proposal_ready`/`skill.auto_applied`,
  `trigger.awaiting_decision`/`trigger.paused_failures`/
  `trigger.budget_exhausted`; `watch.*` зарезервированы до подписок. Остались
  e2e-приёмка на живом стенде (клавиатура, 375 px, обе темы, RU/EN),
  UX-NOTIF-010 (удаление артефакта не убирает уведомление) и проверка отсутствия
  PII в событиях/e2e. Почта и push не вводятся.
- **Прозрачность инструментов:** сделаны контракт payload, эмиссия
  `tool.start/result/error`, проекция, свёрнутая строка и раскрытие в чате,
  оговорка к ответу с сохранением в `app.messages`, лента действий в «Истории
  запусков», `delegation.*` с отдельной строкой субагента, видимость повторов
  через `ToolAttemptMiddleware`, e2e на ширине 375 px, `prefers-reduced-motion`
  и настройка `[activity].expanded_by_default`. Срез закрыт; новые идеи —
  отдельными задачами.
- **Внешний поиск:** провайдеры выбраны и реализованы — Exa и ddgs за одним
  инструментом, квота Exa на разговор и ретраи по статусам;
  `docs/arch/src_infrastructure_search.md`. Осталось: DLP-проверка запросов и
  политика хранения внешних текстов.
- **Память:** поиск по активным файлам — подстрочный (`search_snapshot`);
  векторный/hybrid-поиск и отдельный проход куратора по procedural-правилам не
  входят в текущий срез. `cleanup_history` (окно 20 ревизий/90 дней) требует
  плановой привязки в worker'е — открытый остаток.
- **MCP:** OAuth-flow, квоты на частоту вызовов; `allow_data_egress` остаётся
  декларацией без DLP-проверки. Каталог и discovery
  кэшируются на 5 с (`_CATALOG_CACHE_TTL_SEC`, `_DISCOVERY_CACHE_TTL_SEC`):
  локальная мутация сбрасывает кэш сразу, межпроцессная/внешняя подмена схемы
  видна не позже TTL.
- **Бюджеты:** resume после исчерпания бюджета вместо терминального `degraded`.
- **Полный след завершённого запуска в чате:** реализован ленивой подгрузкой
  `GetRunSnapshotQuery` постранично (`ActivityTraceMixin`, кнопка «Показать все
  шаги (N)», лимит 200 строк/10 страниц). Остаётся browser reuse в E2E и
  визуальные/доступностные автопроверки по отдельному решению.
- **Экспорт разговора:** текст и `caveat` по умолчанию, опция «с действиями»
  (подписи, статусы, длительности). Экспорта разговора в продукте нет вообще.

### P2 — U1: апгрейд Reflex 0.11.0 → 0.12.0 (закрыт; текущая версия — 0.12.1, type-check — ty strict)

Основа — синтез двух read-only исследований (линза A: инвентаризация кода по
20 пунктам гайда; линза B: зависимости/риски/план) с ревью code-reviewer
(Beam `#max`, вердикт `revise` — все findings внесены). Официальный гайд —
[Upgrading to Reflex 0.12](https://reflex.dev/docs/changelog/upgrading/upgrading-to-0-12/);
сверка против HEAD `6beacce`.
Вывод: код приложения уже 0.12-совместим по главным осям (нет server-side
записи чужого state, StateProxy, `rx.html`, backend vars, mixin-конфликтов;
фоновые петли пишут под `async with`; iframe-превью через `src_doc`). Конфликтов
зависимостей нет (транзитивы в lock уже удовлетворяют 0.12). Исполнение —
worker, приёмка кода — Beam `#max`; запуск после коммита текущего чужого
WIP (адаптируемый e2e-файл в его владении). **Статус (2026-12-14):** ядро среза закрыто — ревью Beam `accept`,
коммит `43556d2` (бамп + static_cache + guard + REFLEX_SECRET_KEY +
typings-тени mypy + Literal-фиксы; `--no-verify` раскрыт в сообщении).
**Статус (2026-12-14, шаг A):** mypy-baseline из 5 ошибок в
`chat/composer.py`, `chat/components.py`, `workspace/components/shell.py`
закрыт типизационными фиксами (файлы осиротели после завершения
параллельного стрима; контент равен HEAD, EOL-шум индекса не тронут) —
`make check` зелёный целиком (3856 passed, coverage 78.89), впервые с
апгрейда; hook должен проходить без обхода. Остались: U1b (e2e
raw-socket), тяжёлые гейты (check-db/test-ui/visual/stand) — на чистом
дереве; `audit-osv` исполнен (2026-12-14): новых уязвимостей от бампа
нет, orjson-волна PYSEC принята с обоснованием и триггером (см.
[audit/README](../audit/README.md)); снятие теней `typings/` — при релизе
reflex-components с исправленными стабами.
**Финал (2026-12-14):** все исполнимые гейты зелёные — `make check`
(3856/78.89%), `check-db` (236), `test-ui` e2e 35/35 (сырой сокет
адаптирован под 0.12: session-обмен → namespace+auth → ping/pong;
единственный ред — флейк гонки навигации React Router 8 — закрыт
фиксом локатора, `96d00de`), browser unit 4/4, visual-эталоны без
дрейфа. `make stand` заблокирован предусловием владельца: все процессы
стенда падают на `LLMConfig` («в production профиль 'mistral' требует
api_key») — нужен `MISTRAL_API_KEY` (или другой дефолтный провайдер) в
личном `environment/.env.prod`; после этого приёмка сессий на стенде —
5 минут (`make stand` → POST /_reflex/session: 200 + `__Host-` Secure
cookie). Cookie-нюанс: dev-8913 и stand-8443 делят reflex-куку на
localhost — dev открывать как `127.0.0.1`.

Шаги (гейт → критерий перехода):
1. Lock: `reflex==0.12.0`; комментарий `redis<9` → «0.12 сам требует
   redis>=6.4,<9» (логика без изменений); `starlette` объявить прямой
   зависимостью (19 файлов импортируют без объявления; в lock уже 1.10.0).
   `uv.exe lock` → diff только reflex-family + hosting-cli; `uv.exe sync
   --frozen`.
2. Код: `runtime/static_cache.py` — добавить `/_reflex` И `/_reflex/` в
   `_NON_PAGE_PREFIXES` и в обе формы `_is_no_store` (точное совпадение и
   `startswith`) + regression-тест `POST /_reflex/session` → no-store;
   `chat/follow.py:42-65` — приватный guard `token_to_sid`: проверить на
   живом 0.12, добавить детектор тишины (лог при недоступности namespace;
   тест отключения вкладки), при поломке приватного API — адаптировать.
3. Env/доки: `REFLEX_SECRET_KEY` (≥32 байта) в `environment/.env.prod`,
   `.env.local.sample`, `compose.prod-like.yml` (сейчас отсутствует везде —
   без него рестарт сбрасывает state вкладок); `deployment.md` — `/_reflex/`
   идёт за nginx catch-all (отдельная локация не нужна), HTTPS/Secure,
   секрет/ротация, LAN-warning для `lan-run`.
4. Compile: `make.exe reflex-compile` — без `BackendVarFormatError`/
   `MixinVarNameConflictError`; регенерация `reflex.lock`/`bun.lock`
   (DOMPurify/rehype-sanitize добавят фронтенд-зависимости) →
   `make.exe audit-osv`.
5. Тесты: `pytest tests/unit/ui_reflex` — приватные API
   (`_reflex_internal_init`, `istate.data`, `reflex_base.event`) править
   только по факту падений; `make.exe check` (mypy: возможен EventSpec-шум);
   e2e raw-socket: `socketio_path="/_event"`, `namespaces=["/_event"]`,
   `auth={"token": client_token}` (из sessionStorage
   `reflex:<ws-url>:token`) + session-cookie через `POST /_reflex/session`,
   классификация rejected/accepted сохранена.
6. Полный контур: `make.exe check-db` → `make.exe test-ui` (порт свободен,
   worker остановлен) → при CSS-дрейфе radix 0.12 пере-снять 4 baseline'а
   отдельным прогоном `SISYPHUS_UPDATE_VISUALS=1` (через `cmd.exe /c`).
7. Stand: `make.exe stand` — login, reload, `POST /_reflex/session` 200,
   Secure cookies; cookie-collision dev/stand (кука `ui_reflex` игнорирует
   порты): dev открывать как `127.0.0.1:8913`.

Версионные baseline'ы (отдельным коммитом вместе с шагом 3): README,
`rxconfig.py:72`, `src/ui_reflex/AGENTS.md:50`, `docs/arch/src_ui_reflex.md`
(10 мест), `deployment.md:146`, skills `.skills/reflex-docs`/
`.skills/platform-reflex-ui` (+ `metadata.version` и `skill_lock.py
--write`), корневой `AGENTS.md` §6a, `.opencode/agents/ui-reviewer.md`.

Явно не применимо (не возвращаться): server-side state/`SharedState`
(использований нет; live-sync — polling своего endpoint), app-module env
(`rxconfig.py` грузит dotenv до `rx.Config`; `app.py` выставляет только
`SISYPHUS_*`), HTTPX2/certifi (httpx объявлен напрямую, certifi не
импортируется), формы (все контролы `name=`; чекбокс парсит `"on"`),
`rx.html` (превью — `iframe src_doc`, серверная санитизация уже есть),
`rx.download` (`data=`, не URL), `use_raw=False` в `rx.markdown` (только
проверить сохранение пропа), plotly/enterprise/xy/`@rx.dynamic`/
`_all_routes`/`_ScreenshotPlugin` (нет) — вне scope.

Откат: пин 0.11.0 → `uv.exe lock`/sync → снести `.states/` (dev; state
store DISK, override `REFLEX_STATES_WORKDIR`) / пересоздать `ui` (stand,
volume не выделен) → перезагрузить вкладки. `REFLEX_SESSION_TOKEN_MODE=
warn` НЕ используем: код lock-safe, enforce — дефолт, warn депрекейтится
к 1.0.

Порядок: **U1 до J2–J9** — baseline'ы пере-снимаются один раз до фич, J3
строится сразу на 0.12-санитайзе, без двойной UI-приёмки на двух версиях.
Windows-рантайм (`run.py`: Uvicorn + SelectorEventLoop, `REFLEX_USE_GRANIAN=
false`) — проверять первым живым прогоном `make.exe reflex-run`; при
поломке — отдельный срез (не расширять U1 молча). Главный объём с высокой
дисперсией — тестовая обвязка на приватных API (~30 файлов): править по
факту падений, не превентивно.

### P2 — UX-доработки чата (решения владельца, 2026-12-12)

Основа — сверка UX-ресерча `.project_docs/ux_ui_sisyphys.md` (снимок
`fecbfc8`, reflex 0.10.1) против HEAD `7db5020` (reflex 0.11.0) с
независимым ревью ui-reviewer: 9 находок подтверждены, 3 частично закрыты
после снимка, 2 оспорены решениями кода. Исполнение — блоками J1–J9, каждый
с regression-тестом (падает до фикса) и отдельным коммитом; приёмка кода —
code-reviewer (Beam `#max`), итоговый визуал — ui-reviewer (hy4-flash).
Очередь: **J1 закрыт (`ae1ca31`); U1 (апгрейд 0.12) — до J2–J9; J2+ —
после U1 и коммита текущего чужого WIP.** Полные гейты — на чистом дереве.

**Финал (2026-12-15): вся очередь J1–J9 закрыта.** Коммиты: J1
`ae1ca31`, U1 `43556d2`+`89d4f52`+`8f6f236`+`1a25d65`+`354914b`
(+ skills `2cc5c78`), mypy-baseline `9797987`, U1b `9770384`,
e2e-флейк `96d00de`, статус `3ccc1c4`; J2 `7bdde7a`, J2b `a5fd9e8`,
J3a `3c26c2f`, J3b `3dc0c17`, J4 `23a2e16`, J5 `ea79d2a` (+ visual
`36b07b9`), J6 `808a745`, J7 `42ebd1c`, J8 `f2a0286`, J9 `fcf354d`.
Каждый блок: worker (deepseek) → валидация оркестратора → Beam `#max`
(accept) → hook-коммит. Остатки: stand — предусловие владельца
(MISTRAL_API_KEY); `_capture_ui.py` — ручной helper отстаёт от
details-механики.

Решения владельца по оспоренным пунктам: welcome `align='end'` — оставить;
скрепка с 2026-12-30 работает как generic-вложения (`composer_attach=on`);
слияние шапок — отложено; план `todos` — вкладка инспектора («План / Действия /
Параметры», RU `plan_progress`); чип «Контекст» — поповер в чате; квитанция
HITL — журнальная (`approval.resolved`) + локализация текстов.

- **J1 (закрыт; с 2026-12-30 — legacy):** префикс `task_` и события
  `delegation.*` сохранены только для чтения старых журналов; синхронное
  делегирование и `task`/`task_*` удалены из графов, фоновые задачи идут через
  `*_async_task` и карточки `background_tasks`.
- **J2. Честный тон и подписи:** ошибки HITL/resume наследуют прошлый тон
  (`hitl.py:82-141` без `notice_kind`; `follow.py:197-220`);
  `notice(..., live='polite')` (`components.py:1242,1438`) даёт
  `role='status'` ошибкам вопреки контракту `notices.py:63-67`; `title` для
  обрезанных `model_notice`/`detail`/заголовка разговора; нейтральная
  пилюля «Параметры» с живой подписью «модель · рассуждения»; видимое
  состояние `deciding`.
- **J3/J4 (закрыты, 2026-12-30 — activity redesign):** строки шагов получили
  безопасные превью без JSON/ID/длительности, группы `<details>` стартуют
  свёрнутыми, выборка 3 строк с ленивым полным следом; `legacy delegation.*`
  читается в «Истории»/проекции, а новые фоновые задачи показываются
  карточками `background_tasks`.
- **J5. Продуктовые агенты в чате:** выбор агента на welcome и привязка
  стартеров строятся из платформенных `DEFAULT_PRODUCT_SPECS` (`assistant`;
  `support_assistant` — по флагу) вместо мёртвых `ui_starter_*`; серверный
  `modes['agent']` готов — сегментированный выбор на welcome + привязка
  стартеров; вторая строка-пояснение в карточках-стартерах (`hint`).
- **J6. Одна поверхность решения HITL + журнальная квитанция:** убрать дубли
  (`_answer_artifact` берёт только `approvals[0]`), эмитить `approval.resolved`
  (reserved → implemented) как источник постоянной квитанции в ленте,
  локализовать `status_message` (сейчас только русский в
  `resolve_approval.py`), единая поверхность решения без второго превью.
- **J7. Стриминг рассуждений корневого агента:** расширение каталога
  `reasoning.delta` (вперёд, с `docs/reference/events.md`), извлечение
  `content_blocks`/`reasoning_content` в `stream_helpers.py`, `think` не
  глотать (`projection.py:45`), сворачиваемый блок в UI; `_turn_modes` не
  терять `reasoning` при пустой модели (`conversation.py:663-665`).
- **J8. «Контекст» — поповер в чате:** прикрепление подтверждённых объектов
  контекста (`context_ref`) к ходу без ухода с `/chat` (сейчас — ссылка
  в настройки; решение владельца: заменить на поповер подтверждённых объектов
  с перечитыванием при открытии и чипом-подсказкой черновика).
- **J9. План `todos` — вкладка инспектора:** убрать блок с потолка ленты
  (`components.py:1157-1171`), вкладка «План» рядом с «Действиями» и
  «Параметрами»; семантические статусы вместо одноцветных бейджей; RU-сводка
  `Готово {done} из {total} шагов` (`plan_progress`).

Обновление 2026-12-28: HITL 2.0 (причина отклонения и история решений) и
переписывание последней реплики включены в срез; сворачиваемый инспектор-drawer
реализован (`workspace/components/inspector.py::inspector_drawer`), это не долг.
Без отдельного решения по-прежнему остаются native-режим субагентов и perf-фаза
(`@rx.memo`/client-state/неконтролируемый композер — сначала сверка API reflex
0.12.1 с `llms.txt`); навигацию и inline-notice не переделываем (решение
2026-12-26).

LISTEN/NOTIFY: эмиссия сигналов и UI-слушатель (`runtime/pg_notify_listener.py`
+ `WakeBus` + polling fallback) включены в поставке после локального W7-замера
2026-12-27 (`LISTEN_NOTIFY_ENABLED=true` в `environment/.env.local.sample` и
`.env.prod`); class default остаётся `false` страховкой, без DSN/секрета —
честный `degraded` и polling fallback. Детали замера и команды — раздел
«Решения 2026-12-28» и [src_ui_reflex](../arch/src_ui_reflex.md).

### Screening v1 (decision-model): решения и техдолг (реализация 2026-12-14)

Jev-подобный вероятностный слой называется `screening`: имя `decision` занято
HITL (`app.decisions`, `application/approvals/dto.py::Decision`). План фаз 0–2
сведён 2026-12-14 (worker DeepSeek + независимое ревью Beam Contributor `#max`);
шаги 1–5 реализованы тем же днём (коммиты `4ffc4b5`, `7557846`, `d853732`,
`80979ee`, `cb6f173`), ревью `#max` — accept без подтверждённых дефектов,
полный `make.exe check` зелёный (coverage 79.55%). Канон архитектуры —
`docs/arch/screening.md`. Открытые пункты:

- **Владение `registry.py` + `assembly.py` — динамическое** (решение
  владельца 2026-12-14): постоянного владельца нет; перед правкой файл
  перечитывается, при активной чужой правке — уступить и вернуться позже,
  свои hunks коммитить точечно (§7 корневого AGENTS.md).
- **Распил/упрощение исполнено 2026-12-14** (вердикт владельца: A+B+C):
  `assembly.py` 991 → 629 строк — блоки auth/agent_stack/engagement/
  screening/research вынесены в `factories/` (коммиты `2a45b10`, `6049135`,
  `726e05d`, `3f3fd64`, `5a97ce5`; ревью Beam `#max` — accept без
  дефектов; полный `make.exe check` зелёный, coverage 79.65%). `registry.py`
  сознательно не дробится (решение — `src_agent_core_registry.md`);
  канон «фича = фабрика + поле контейнера + одна строка вызова» —
  `src_bootstrap.md`.
- **Shadow PoC (шаг 6 плана) отложен** до появления внешнего typesafe
  endpoint (решение владельца 2026-12-14). Замер `would_block`/латентности
  без стенда не проводится; `content_mode='text'` дополнительно требует
  sentinel-тестов и отдельного одобрения. Остаточные ограничения v1 из
  ревью: нет in-flight дедупа двух конкурентных одинаковых вызовов (только
  стоимость, решение идемпотентно); LRU бюджета/дедупа деградирует свыше
  ~512 параллельных runs.
- **Обновление агентного стэка завершено** (2026-12-14, `a1f2bd9`):
  deepagents 0.7.49, langchain 1.6.0/core 1.9.4, langgraph 1.3.3,
  checkpoint-postgres 3.3.0; OSV — 0 блокирующих; ревью `#max` accept,
  P3-находка (граница `truncated` в grep) закрыта `3343797`. Позиция
  screening-middleware подтверждена по 0.7.49: `_apply_custom_middleware`
  graph.py:223-263, вызов :1039, HITL в хвосте :1029.

### Отложено по решению (feature requests)

Не задача, а зафиксированная идея: возвращаться к ней только вместе с выбором
продуктовой модели, а не «потому что можем».

- **Async-субагенты — реализовано 2026-12-30.** Решение и последствия —
  [ADR async subagents](adr_async_subagents.md); sync-делегирование удалено,
  остаются rollout-флаги `SUBAGENT_TASKS_ENABLED`/`SUBAGENT_TASKS_AUTO_WAKE` и
  production-наблюдение.
- **Использование оценок ответов.** Лайк/дизлайк уже хранится по паре
  `(conversation_id, run_id)` и не меняет ответ, данные и run. Дальше — продуктовое
  решение: агрегаты для evals, выгрузка, влияние на промпты или отказ от
  использования сигнала. Сейчас сознательно отложено.

### Припарковано из рабочей памяти (`.project_docs` закрыт)

Проверено по коду на момент закрытия; сюда перенесено только то, что осталось
открытым и не является дефектом.

- **Вложение файла в ход чата — реализовано 2026-12-30.** Generic-вложения
  (`txt/md/csv/docx/pdf`) с лимитами и безопасным извлечением, `composer_attach=on`;
  текст передаётся в ход как маркированные недоверенные блоки, сырые байты не
  попадают в события, `rx.State` хранит только превью/текст черновика. Открыто
  production-наблюдение и отдельная vision-ветка (изображения отклоняются).
- **Модель для целей.** `StartGoalUseCase` принимает только `goal_id`/`prompt`:
  цель всегда идёт на провайдера поставки, выбор модели из чата не
  пробрасывается. Нужно решение: передавать `model`/`provider` (сервер сам
  снимает `secret_refs` владельца) или явно запрещать пользовательскую модель
  для целей с сообщением.
- **Типизированные ошибки провайдера.** SDK/HTTP по-прежнему сводятся к
  `llm_error`; кодов `provider_auth`/`provider_model_not_found`/
  `provider_rate_limited`/`provider_unreachable` нет. Нужна безопасная
  маппинг-таблица, чтобы UI показывал причину, а не общий текст.
- **Один валидатор идентификатора модели.** `add` провайдера проверяет только
  длину/обрезку (`_normalize_models`), а выбор запуска — регуляркой `_MODEL_ID`.
  Часть идентификаторов принимается в профиль и отклоняется при запуске; нужен
  общий доменный валидатор.
- **Ключ LLM на HITL-resume — закрыто Secret Vault.** Ключ пользовательского
  провайдера хранится зашифрованным в `app.user_secrets`, а запуск/resume несёт
  `app.run_inputs.secret_refs`; открытый остаток — внешний KMS/escrow KEK (см.
  выше).
- **Живой E2E провайдерного пути.** E2E использует fake worker; сценарий
  «добавить провайдера → ключ → модель → запуск → `app.runs.provider/model`»
  не покрыт и требует живого ключа.
- **`rx.data_list` вместо самописных пар «подпись — значение».** Решили не
  внедрять: текущие пары несут ARIA-связи и проверены визуальными эталонами,
  замена DOM без функциональной выгоды. Решение пересмотреть, если появится
  требование единой семантики списков.

### Явно не делать

- Строить отдельный чат на каждую специализацию как главную навигацию.
- Drag-and-drop Kanban до определения объектов и переходов.
- Публиковать наши инструменты как MCP-сервер.
- Давать агенту управление настройками, MCP-грантами, ключами провайдеров и
  share-ссылками: это конфигурация безопасности, а не контент, — такие действия
  остаются за пользователем в UI.
- Переписывать persistence на ORM или Alembic без срабатывания триггеров из
  [src_infrastructure_persistence](../arch/src_infrastructure_persistence.md).

### Старт линии платформы

Вынос движка из прикладного продукта в публичную базу зафиксирован
[ADR-0001](../adr/0001-engine-extraction.md): границы вынесенного, имена
(`sisyphus-platform`), что осталось за пределами базы и правила дальнейшей
анонимизации. Прикладные домены исходного продукта удалены из домена,
application, persistence и UI; база поставляет абстрактный agentic workspace —
durable runs, HITL, память, цели, conversation sharing, пользовательские MCP,
веб-поиск, голосовой ввод, поддержку и наблюдаемость Phoenix.

### Синк 2026-12-17 (снапшот `sisyphus@e8f381b`)

Перенос движковых изменений источника в платформу (96 коммитов после
`7db5020`; статус — завершён 2026-12-18: локальные гейты `make check`,
integration на PostgreSQL и UI-приёмка зелёные; детали — `CHANGELOG.md`).
Перенесено: движок (API `/api/v1` с Bearer/CLI-токенами, фоновые
исследования, screening, обновления HITL/квитанции `approval.resolved`,
reasoning-стриминг, tool search и раскрытие скиллов, graceful degradation,
миграции `250/260/270`, i18n-ключи, coverage floors), бампы фреймворков
(Reflex 0.12.0 и агентный стек) и обновлённая документация (`docs/arch`,
`docs/reference`, `docs/user`, реестр `docs/README.md`). Исключено:
прикладные домены, спеки, скиллы, UI-секции и документация исходного
продукта, не входящие в платформу; провенанс — только ADR-0001 и
genesis-раздел `CHANGELOG.md`. Сохранены платформенные переименования
(`context_ref`, `allow_data_egress`, `product_tools`, `storage_backend`,
`task.*`/`communication.*`, агенты `assistant`/`support_assistant` и
системный `research_assistant`) и 6 видимых секций навигации с добавленной
секцией `research`.

### Догон 2026-12-18 (7 коммитов `sisyphus@e8f381b..977243c`)

Синхронизированы новые коммиты источника после снапшота `e8f381b`
(`977243c9bcfee548619848d312014c7d05eb402a`). Перенесено: sandbox-воркеры
`code_worker`, `data_analyst`, `doc_analyst`, benchmark-only
`integration_worker` и их typed-tools (`run_playwright`, data/doc tools,
base64 runner), проброс `allow_shell_execute` субагента в tool policy;
фабрика `web_access.py`, generic `web_search`/`fetch_page`, PinchBench
wrapper v2, адаптеры GAIA2/tau2, CLI-шимы `gws`/`gh`, dev-UI bench;
Dockerfile sandbox и документация (`docs/arch`). Локальные адаптации:
`PublicWebPort`/DTO из `application/search`, `tool_catalog.py` (каталог инструментов
платформы), спеки `assistant`/`research_assistant` в тестах,
нейтральный текст tracing-теста. Исключено: прикладные домены источника, не
входящие в платформу, и его незакоммиченный WIP (capabilities/selection/queue
и др.). Статус — завершён 2026-12-18: локальные гейты (`make check`,
integration, E2E, визуальный эталон), независимые ревью и CI 12/12 зелёные.

### Синк 2026-12-20/21 (`977243c..6b9693e7` + remote-only `32b27719`)

Перенесены локальная линия источника `977243c..6b9693e7` (27 коммитов, включая
внутренний MCP-шлюз) и remote-only UI-коммит `32b27719` (шкала TYPE и подписи
экспорта); ветки источника разошлись на общем предке `ffb73781`. Движковые
механизмы адаптированы к платформе: `InternalMCPGateway` и deferred-раскрытие
для `assistant`/`support_assistant`/`research_assistant`, скилл `structured-plan`
с `include_tools`, `required_tools` explicit, `LoopGuard` 10/200,
`application/shared/envelope.py`, typed `AppContainer` + speech port + lazy
apps, батчевые порты/heartbeat/redaction/run metrics, миграции `271`–`273`,
`060_retention_lag`, maintenance checksum-ledger, `sqlglot` db-verify,
observability L1/L2/L3, browser loop/Windows self-pipe, TTL-кэши, UI-конфиг
`config/ui.toml`, `TYPE`-only, visible-poll/anchors, распилы компонентов и
state/projection, 3 вкладки инспектора, RU `plan_progress`, стартеры
`plan`/`memory`/`web`, `show_agent_switcher`. Toolchain: Python 3.14.10 only,
`uv sync --locked`, `ty` strict blocking, CI 10 job-ов, sha256 checkout,
floors, restore_drill и digest-ы сохранены. Исключены прикладные домены, спеки,
скиллы, промпты и UI исходного продукта, не входящие в платформу; 16
CRLF-файлов источника проигнорированы. Статус: локальные гейты (`make check`,
integration, E2E, visual, browser-unit) зелёные 2026-12-21; CI — финальный
прогон после push.

### Синк 2026-12-22 (`6b9693e7..a58fe821`)

Перенесены 72 коммита источника (`a58fe821`): memory v2 — S3 content plane
и PostgreSQL control plane (`310`/`320`), куратор памяти, inbox, пользовательские
скиллы, продуктовая библиотека из 2 файлов (`PRODUCT.md`/`MEMORY_AND_EVIDENCE.md`),
удаление Memory v1 (`340`); ветвление разговоров (`330`), метаданные и
идентичность моделей, decision models (router/auto-mode/классификаторы),
usage-учёт субагентов и `checkpoint_durability`; сквозной trace
accept→worker→finalize и `run.trace_parent` (`300`); единый body-limit и
JSON-конверт ошибок, `http_factory`, MCP DNS-rebinding pinning, лимиты поиска,
S3-бэкенды памяти/inbox/skills/product и user input backend; `RuntimeEnvConfig`
и dotenv, фиксированная схема `langgraph`, удаление in-memory fallback,
`274_langgraph_indexes`, `schema_perf.py`, retention parity; общий редизайн UI
(design/surfaces/appearance, fork UI, память/скиллы, shortcuts, research) и
`make build`/`stand-build`. Исключены прикладные домены, спеки, скиллы,
промпты, UI-сценарии, доки и тесты исходного продукта; 16 CRLF-файлов
источника проигнорированы; провенанс — только ADR-0001, `CHANGELOG.md` и
`sync_rules.toml`. Сохранены платформенные контракты (`context_ref`,
`allow_data_egress`, `product_tools`, `storage_backend`, `task.*`/`communication.*`,
`platform.*`, `assistant`/`support_assistant`/`research_assistant`,
`structured-plan`, sha256 checkout, 10 CI jobs/3.14.10, coverage floors,
restore-drill order, `module_size`, devtools.sync, 3 вкладки инспектора и RU
`plan_progress`). Статус (2026-12-24): перенос завершён; все срезы получили
независимое ревью `beam-contributor#max` (accept), локальные гейты
(`make check` 5758 passed, integration 248 passed, E2E 34 passed, browser-unit 1,
визуальные эталоны `chat-welcome-*` пересняты на платформенном UI) и
финальная приёмка зелёные; state и CI обновляются после push.

- **Открытый долг синка 2026-12-22:** автоматический application sweeper для
  `users/<id>/input/` по `StorageConfig.ttl_days` (3 дня) не реализован.
  Исходные байты удаляются при удалении аккаунта (весь префикс `users/<id>/`)
  и явном удалении объекта; бакетный lifecycle запрещён. Доки описывают
  заявленный TTL, а не автоудаление. Триггер: появление generic input-домена
  или загрузки пользовательских файлов вне исключённых прикладных доменов.

### Промпты и разделения агентов (сверка 2026-11-24, HEAD 981a661)

Системные промпты живут в `src/agent_core/prompts/system/*.md`
(frontmatter `name/version/description`, loader fail-closed) и подключаются
спеками (`AgentSpec.system_prompt`/`AsyncSubAgentSpec.system_prompt`/
`PreActionReviewerSpec.system_prompt`); `PromptRegistry` (включая
`async_subagents.rules`) и `SkillsMiddleware` — канал доставки. Открытые
хвосты, каждый с триггером:

- **Метаданные агентов.** `ui_label`/`ui_starter_label`/`ui_starter_message`
  читает composition root `product_agent_options` для каталога и подписей
  агентов; сценарные стартеры welcome — i18n-ключи
  `chat.welcome.starter_*_prompt`, а не метаданные спек.
- **Phoenix-привязка `prompt_trace_context` — закрыта.** Шаблон подключён к
  live-пути: `prompt.name`/`prompt.version` пишутся в активный спан, а
  `trace_context` переносит `prompt_name`/`prompt_version` в `log_context`.
- **Поведенческие evals промптов** (`assistant` 1.0.1,
  `support_assistant` 1.0.1, `research_assistant` 1.1.0,
  `memory_curator` 1.0.0; paired trials на целевой модели по лестнице
  `prompt-and-skill-architect`) не выполнялись: проверены статикой,
  unit-контуром и drift-guard инвариантов; первый запуск — по решению
  владельца на живом стенде (qwen3:8b + mistral-large).
- **Поведенческие evals продуктовых скиллов** (`structured-plan`):
  доставка проверена сквозным unit-тестом (секция скиллов в системном
  промпте) и контрактами формата/layout/инструментов, но paired
  baseline/candidate на целевой модели не запускались
  (DELIVERED_UNEVALUATED). Метрики для триала — activation (`read_file`
  скилла в трейсе до целевого инструмента) и outcome (grounded-цитаты с
  первой попытки, unknown вместо догадки).

## DB-план (ADR-DB-001): прогресс

Обоснование варианта 2, оценка нагрузки, отклонённые альтернативы и исходные
риски — [ADR-DB-001](adr_db_001.md); актуальные статусы рисков — в его шапке.

**Закрыто:** WP0.3–WP0.6, WP1.1–WP1.6, WP2.1–WP2.3, WP3.1–WP3.4; доказательства —
коммиты в ADR и `docs/arch/` (persistence, deployment), статусы рисков — шапка
ADR. Остаются только следствия, которые нельзя восстановить из кода:

- **LangGraph живёт в схеме `langgraph`.** Копии в `public` запрещены, startup
  fail-closed при открытии пула не пускает процесс с копией.
- **`/readyz` сверяет head ledger** с `db/migrations`; каталог данных —
  `db/catalog.toml` (40 таблиц: 34 `app.*` + 6 `langgraph.*`), сверка —
  `scripts/db/db_catalog.py --check`.
- **Удаление не восстанавливается из копии:** append-only реестр удалений пишется
  fail-closed до `delete_user_data`, `scripts/db/replay_deletions.py` обязателен
  в `db_restore.sh`.
- **`message.delta` не живут после терминала:** их удаляет терминальная
  транзакция; `app.run_events` — транспорт, долговременная копия ответа —
  `app.messages`.
- **Checkpoint-resume:** первый обрыв с непотраченной попыткой возвращает запуск
  в `accepted` с маркером `checkpoint_resume`, worker продолжает граф через
  `astream(None)`; после лимита — `interrupted`.
- **Финал без потерь:** недоступность БД в `PostgresRunFinalizer` —
  `RunFinalizeUnavailableError`, повтор с backoff, пока жив lease; после окна —
  reconcile.
- **Окно истории 40/20** задано в `config/agents.toml`; retention чекпоинтов
  равен 6 месяцам разговора (`purge_inactive_conversations`,
  `purge_old_checkpoints`).

Осталось из ближайшего:
- **WP0.7 периметр Phoenix**: контракт и процедура LAN-проверки
  в [security](../arch/security.md), contract-тест prod-like; фактическая
  проверка с другого хоста — release gate по релизному чек-листу выше.
- **Release gate (при появлении production)**: WP0.1/0.2 (HA/PITR,
  синхронный standby, бэкапы по расписанию, production-drill), повторный
  замер checkpoint/durability на production-объёме.

### Фаза 2 — закрыта

Правило: **одно хранилище = порт + один PostgreSQL-адаптер + запись в
`db/catalog.toml` + миграция + интеграционный тест.** Новый `Postgres*` без
упоминания в `tests/integration` валит
`test_every_postgres_adapter_has_integration_coverage`. `InMemory*` и прокси в
`src/infrastructure/persistence` отсутствуют (ratchet = 0), `StorageBundle`
выбирает backend до сборки контейнера, `bind_run_storage` удалён. Оставшиеся
`InMemory*` — доменный двойник в `tests/support/storage`, а не рабочий адаптер.

Срезы 5–6 закрыты: двойники перенесены в `tests/support/storage`,
прокси и `_BaseProxy` удалены, `AppContainer` и `RunStackDeps` типизированы
портами, `storage_backend` показывает backend в runtime status. Contract-бюджеты
`InMemory*` и прокси = 0, тест переключения прокси удалён, интеграционный контур
persistence идёт на реальном PostgreSQL.

Критерий приёмки выполнен: все `Postgres*`-адаптеры покрыты
`pytest tests/integration --require-db`; перечень тестов по адаптерам не
дублируется — инвентарь даёт contract-тест.

### Фаза 3 — закрыта

WP3.1–3.4 закрыты: транзитные дельты не живут после терминала, run- и
задачи куратора памяти идут через общее ядро. Откат — unified-режим включается
только флагом `SISYPHUS_UNIFIED_TASK_WORKER` (по умолчанию выключен): штатный
контур — отдельные `make worker` и `make memory-worker` (куратор), unified
заменяет их обоих. Production-подтверждение на реальном объёме — release gate.

### Фаза 4 — по триггерам, не по календарю

Read-only отчёт `scripts/ops/phase4_triggers.py` / `make phase4-triggers`
принимает внешние метрики (`--metrics`); команды, пороги и классификация —
[deployment](../arch/deployment.md). На dev-БД и на synthetic prod-like замерах
ни один триггер не сработал, поэтому партиционирование `app.run_events` и
внешний UI-state не включаются; LISTEN/NOTIFY включён по локальному W7-замеру
с polling fallback (см. [src_ui_reflex](../arch/src_ui_reflex.md));
production-значения — release gate, synthetic нельзя экстраполировать на месяц.

### Зафиксированные решения (Q1–Q5)

1. **Q1 «нельзя терять»** — T1: подтверждаемые данные, документы, HITL,
   сообщения, память (контент в S3 — бэкап бакета отдельно от `pg_dump`).
   Прогресс run и ответ LLM регенерируемы: R5/R6 — качество, не SLA; фаза 3 —
   P2.
2. **Q2 production** — пока нет; WP0.1/0.2 и production-замер — release gate.
3. **Q3 checkpoint** — ориентиры 1–10 КБ/шаг, 30 шагов ≈ 0.5–5 МБ, windowing
   ~40 сообщений ≈ 80 КБ; пороги run > 5 МБ / тред > 100 МБ.
4. **Q4 фоновая работа** — два типа `TaskType` в общем ядре (`agent_run`,
   `memory_curation`); `app.research_tasks` — отдельный durable тип карточки
   (миграция `270`, 1:1 с запуском), исполняется через run-core без собственного
   worker/очереди. Gate варианта 3 (DBOS) срабатывает при 3+ независимых
   механизмах фоновой работы/очередях.
5. **Q5 PII/бэкапы** — старый разговор продолжается с полным контекстом;
   удаление распространяется на бэкапы/PITR через append-only реестр удалений и
   replay (`scripts/db/replay_deletions.py` обязателен в restore).

## Тестовый контур

Состав гейтов, команды и пороги — `AGENTS.md` §1 и `Makefile` (канон; здесь не
дублируются). Правила, которые нельзя вывести из команд:

- **`tests/integration`** требует `SISYPHUS_TEST_DATABASE_URL`; при `--require-db`
  skip становится fail. Для release — `make check-db`.
- **`tests/e2e`** — прод-сборка Reflex (prebuilt/manifest), Chromium,
  изолированная PostgreSQL (`SISYPHUS_E2E_DATABASE_URL`/`SISYPHUS_E2E_ADMIN_URL`,
  без dev-БД и fallback), порт 8913, session-lock и failure-артефакты
  `.ui_tests/`; `make test-ui TARGET=...` идёт через `scripts/dev/e2e_runner.py`
  и передаёт `--require-ui`, где skip = fail. Worker в E2E ограничен
  E2E-пользователем и не делает глобальный reconcile. stdout сервера дренируется
  фоновым потоком: иначе pipe заполняется и страница перестаёт отвечать на
  поздних шагах сценария. Не покрыты по-прежнему цели, уведомления,
  `reasoning.delta`, полный MCP-поток, живой LLM-провайдер и голосовой ввод.
- **`tests/live/`** — opt-in: `SISYPHUS_LIVE_PROVIDERS=1 uv run pytest tests/live -m live -q`.
- **Правила:** regression-first (сначала падающий тест), детерминизм (фейки,
  `httpx.MockTransport`, без платных API), зеркалирование модулей в тестах,
  не пинить версии пакетов.
- **Ключевые зоны:** `tests/unit/agent_core/` (middleware, бюджеты, async-воркеры,
  pre-action review, compaction), `tests/unit/test_run_executor.py` (stream,
  HITL, usage/cost, context), `tests/unit/application/` (runs, worker, HITL,
  queries, storage), `tests/unit/ui_reflex/` (проекции, activity, background
  tasks, state, follower), `tests/contract/` (границы слоёв,
  `test_sync_subagents_disabled.py`, visibility matrix, docs registry),
  `tests/integration/` (PostgreSQL, `test_postgres_subagent_*.py`), `tests/e2e/`.

Остаток проверок (подтверждён на `d1d1b58`):

- **Покрытие PG-адаптеров.**
  `test_every_postgres_adapter_has_integration_coverage` ищет имя класса
  подстрокой в тексте `tests/integration`, поэтому упоминание в комментарии
  закрывает проверку. Критерий: поиск инстанцирования `PostgresX(` в
  интеграционных тестах.
- **Порядок миграций.** Guard «новый файл не вклинивается перед применённой»
  живёт в `scripts/db/db_manager.sh`, а
  `tests/unit/infrastructure/test_db_inventory.py` читает строки скрипта.
  Критерий: поведенческий тест — применить N миграций на временной БД, добавить
  файл с меньшим префиксом и получить отказ; текстовые проверки остаются smoke.
- **Ownership и concurrency.** Матрица A/B со сверкой БД уже есть
  (`test_postgres_tenant_isolation.py`: разговоры, запуски, предложения,
  память, MCP, ссылки, удаление аккаунта), барьер — в гонках запусков
  и удалении разговора (`test_postgres_run_races.py`,
  `test_postgres_conversation_delete.py`, `test_postgres_run_store.py`).
  Остаток: снапшот A до и после отказа B для LLM-провайдеров, оценок ответа и
  `web_search_usage`; два независимых пула и `asyncio.Barrier` для upsert оценки
  и claim задачи куратора (`test_postgres_memory_curation.py` — один победитель,
  `attempts=1`). Критерий: отказ B не меняет БД A, а параллельные вызовы дают
  один детерминированный результат.

## Живые провайдеры (ручная приёмка)

1. `make deps`, затем `make check`.
2. Ollama: модель `qwen3:8b-q4_K_M`, эмбеддинги `nomic-embed-text`;
   `check_provider('ollama')` → `available=True`, `model_available=True`.
3. Tool-calling: Hermes-формат, `num_ctx=8192`; при выгрузке слоёв — 4096–6144.
4. Внешний провайдер: ключ в dotenv стенда (`environment/.env.local`),
   `check_provider(...)`, строгая JSON Schema (`additionalProperties: false`).
5. Phoenix: `make phoenix-up`, агент с `todo_list=True` и саб-агентом; спаны
   родителя и саб-агента в одной `session.id`, без упора в `model_call_limit`.

## Доступность (ручной чек-лист)

Глобальные шорткаты (`assets/shortcuts.js`): `Alt+1…8` — разделы, `Alt+N` — новый
чат, `Alt+M` — поле сообщения, `Alt+D` — карточки решений, `Esc` — снять фокус;
подтверждение правок клавишей намеренно не выполняется. Подписи используют 11-й
оттенок Radix (9–10 — фоны, не текст), фокус рисует токен `focus_ring`.

Проверить: полный проход клавиатурой; возврат фокуса из форм/оверлеев; чтение
скринридером навигации и notice; контраст в обеих темах; стриминг не перехватывает
фокус; diff читается последовательно; масштаб 200% и узкий экран.

Остаток: нет axe/pa11y и полного Playwright-теста фокус-порядка; E2E проверяет
только переходы `Alt+…`, фокус поля сообщения и разрешение токенов темы.

## Performance

- Методика: `make perf`, 3 сессии × 9 замеров, медиана медиан; `spread > 50%`
  означает шумную среду и запрещает выводы. Профиль — `cProfile`.
- Baseline (2026-11-01): `worker-tick-memory` 20.5 мс/20 ходов;
  `pg-worker-single-40` 29.6 мс/ход; `pg-worker-concurrent-40` 10.7 мс/ход
  (×2.8 к одному worker'у); `ui-cold-start` ~5.3 с.
- Где время: несколько autocommit-коммитов на ход worker'а и cold start импорта
  UI. Оба требуют структурного решения, не локальной правки.
- Правило: не оптимизировать без профиля и повторяемого baseline.

## Окружение и операции

- Среда разработки: NTFS, CRLF в дереве, `uv.exe`/`make.exe`/`git.exe`, WSL для
  POSIX-скриптов, `psycopg` + `SelectorEventLoop` — `AGENTS.md` §0.1 и §6.
- **Локальный гейт до коммита:** `make check-fast` и git-хук `make hooks-install`;
  хук обходится `git commit --no-verify`. Состав гейтов — `AGENTS.md` §1.
- Ollama: GTX 1660 Ti Max-Q 6 GB, `qwen3:8b-q4_K_M`, `num_ctx` 4096–8192,
  `LLM_OLLAMA__NUM_PREDICT=1024`, `LLM_OLLAMA__REASONING=false` (иначе thinking
  съедает лимит и `content` пустой). Первый вызов после загрузки — до ~2 минут,
  далее `keep_alive=30m`.
- Безобидные предупреждения: `Missing tracer for spans` (Phoenix выключен),
  `Video dependency probe failed` (optional `[video]`).
- Dotenv стенда — `environment/` (`.env.local` не в git); справочник значений — `environment/.env.local.sample`, prod-шаблон — `environment/.env.prod`, данные поставки — `config/*.toml`.
- База: `make db-up` → `make db-setup` (init + migrations + cron + status),
  `db-cleanup` — retention вручную, `db-verify` — офлайн-проверка раскладки и
  синтаксиса SQL (`sqlglot`).
  SQL-файлы живут в управляемой раскладке `db/` с числовыми префиксами.
- **Весь стек одной командой:** `make up` (`python -m scripts.dev.dev_stack`):
  поднимает Postgres, Phoenix (если `PHOENIX_ENABLED`), применяет схему, запускает
  worker, memory-worker и UI, ждёт готовности и держит процессы до Ctrl+C. Каждая
  попытка пишет свой лог `logs/<имя>.<метка>-<pid>.log`, а `logs/worker.log`,
  `logs/memory-worker.log` и `logs/ui.log` — общие хвосты: они только дописываются,
  с заголовком `=== запуск … (PID …) ===`, поэтому повторный запуск не стирает лог
  живого процесса. Готовность, классификация отказа worker'а и сбой сборки UI
  читают лог своей попытки, а не общий хвост. Флаги `--no-phoenix`,
  `--skip-setup`, `--no-worker`, `--dry-run`,
  `--check`, `--timeout`. UI при старте всегда собирает прод-фронтенд (Reflex не
  умеет пропускать сборку), а prerender на Windows иногда рвёт соединение с
  собственным preview-сервером: падение сборки повторяется один раз, лог первой
  попытки — `logs/ui.<метка>-<pid>.build-failure.log`. Занятый порт 8913
  проверяется до сборки, дочерние логи пишутся в UTF-8. Если стек уже работает,
  второй worker не берёт advisory lock: запуск сообщает «уже запущен», проверяет
  ответ UI и выходит с кодом 0, не останавливая процессы живого стека; мёртвый UI
  при занятой БД — отказ, а не успех.
- **Prod-like стенд:** `docker compose -f compose.prod-like.yml up -d --build`
  поднимает `postgres-app`, `postgres-phoenix`, PgBouncer (transaction mode,
  prepared statements), migrate, UI, два run-worker'а (`ALLOW_MULTIPLE=true`),
  memory-worker, Phoenix и NGINX с self-signed TLS на `https://localhost:8443`.
  Phoenix закрыт TLS-прокси `phoenix-tls`, auth включён; app экспортирует
  `https://phoenix-tls:6006` с CA-сертификатом. Release-роль
  `sisyphus_migrator` делает DDL, runtime `sisyphus_user` получает только DML.
  Ollama должен быть доступен хосту (`host.docker.internal:11434`); пароли —
  dev-дефолты. Проверено: `/readyz` 200, оба worker'а в multi-режиме,
  перезапуск PgBouncer восстанавливает пул, kill одного worker'а не
  останавливает второй, runtime DDL запрещён, OTLP-спан дошёл до Phoenix.
  Нагрузочный override — `compose.loadtest.yml`; он скрывает реальные worker'ы
  профилем `loadtest-disabled` и добавляет фейковые executor'ы + loadgen.
- **Контейнеры:** `make build` собирает все прикладные образы prod-like контура
  (`sisyphus-migrate`, `sisyphus-ui`, `sisyphus-worker`,
  `sisyphus-memory-worker`) через `compose.prod-like.yml`; те же цели вручную —
  `docker build --target worker -t sisyphus-worker .`,
  `--target memory-worker -t sisyphus-memory-worker .`,
  `--target migrate -t sisyphus-migrate .` и `--target ui -t sisyphus-ui .`.
  Worker запускает Chromium под non-root
  (проверено); UI содержит `docs/user`, HEALTHCHECK на `/healthz`, компилирует
  frontend на сборке и пересобирает bundle при старте без сети (Bun прогрет).
  `SISYPHUS_BACKEND_HOST=0.0.0.0` уже задан в образе; с `APP_ENV=prod` и живой
  БД `/readyz` отвечает 200, `auto_setup=false`.
- **Phoenix — отдельное хранилище.** Это не Postgres приложения: по умолчанию
  SQLite (`sqlite:////mnt/data/phoenix.db`) в собственном volume
  `sis-phoenix-data`; при старте видны SQLite-миграции, а на диске появляется
  `phoenix.db`. Postgres для Phoenix допустим только как отдельная БД/инстанс;
  совпадение с `DATABASE_URL` проверяет `scripts/dev/dev_stack.py --check`.
  Образ зафиксирован по digest (обновление — осознанный шаг; переопределяется
  `PHOENIX_IMAGE`).
- **Локально auth Phoenix выключен** (`PHOENIX_ENABLE_AUTH=false`): в актуальном
  образе он включён по умолчанию, и OTLP-ingestion без ключа получает 401.
  В production auth включают и выдают приложению `PHOENIX_API_KEY`.
- Postgres для разработки слушает только loopback (`127.0.0.1:5432`).
- **Аудит проекта:** `make audit` = pip-audit (runtime и dev) + OSV (Python и
  npm) + SBOM; отдельные виды — `audit-deps`, `audit-deps-all`, `audit-osv`,
  `audit-sbom`, `audit-perf`, `audit-mutation`. Артефакты и `summary.md` —
  `logs/devtools/audit/`, чистка — `audit-clean`; список проверок —
  `audit-list`. Реализация — `devtools/audit`, CI —
  `.github/workflows/audit.yml`.
- **Frontend-фиксы:** `katex` закреплён override до `0.18.11`
  (CVE-2026-103923, prototype pollution в KaTeX обходил trust-ограничения).
  `minimatch@10.2.6` (CVE-2026-118764) принят как риск: он только в сборке
  React Router, а override на 11 ломает route config.
- **Спаны в Phoenix локально не маскируются** (`mask_spans = false`): значения
  вида `__REDACTED__` мешают отладке. Production-профиль
  (`config/tracing.prod.toml`) возвращает маскирование, плюс инвариант не даёт
  запуститься с выключенным маскированием. Локально тексты промптов и ответов
  пишутся в спаны (`capture_content = true`); production оставляет их скрытыми.
- **Образ Phoenix** — `arizephoenix/phoenix:v23.2.0` (зафиксирован digest).
- **Пакет `arize-phoenix` — 23.2.0**, как и образ, ставится отдельно
  (`uv pip install arize-phoenix==23.2.0`) только для локального `autostart`.
  Runtime-экспорт — `arize-phoenix-otel`. `mcp`
  обновлён до 2.x: клиент переведён на `streamable_http_client` +
  `create_mcp_http_client`, пагинацию через `PaginatedRequestParams` и
  snake_case-поля SDK (`input_schema`, `next_cursor`, `structured_content`,
  `is_error`). Интерактивный `InputRequiredResult` вне политики инструментов и
  возвращает ошибку вызова.

## Harness: принципы и eval

Не откатывать:

1. Model-family адаптация (`HarnessProfile`: Hermes для Qwen3, strict JSON для
   Mistral, запрет tools для Codestral, `strip_think_tags`).
2. Composition root без глобальных middleware: свежие экземпляры на агента.
3. Privacy-guard fallback: локальная модель не уходит в облако без
   `allow_external_fallback`; у ревьюера и async-воркера своя пара
   primary/fallback, чужие fallback-модели родителя не наследуются.
4. Двухслойная защита ФС/shell (`excluded_tools` + `AgentToolPolicyMiddleware`),
   `filesystem_mode='read_only'`.
5. Durable run-core + worker: запуск и HITL переживают рестарт, PII-вход
   удаляется.

Eval:

- `tests/fixtures/harness_eval_cases.json` + `tests/unit/test_harness_eval_cases.py`:
  классы `read/update/approval/degraded/limit/loop/injection/
  tool_down_optional/tool_down_required`; тест запрещает неизвестные предикаты.
- Детерминированные прогоны — unit/fault-injection; memory-класс и его кейсы
  удалены вместе с Memory v1 (остался предикат `no_memory_write`).
- Ручной LLM-протокол: фиксированные model/harness version, бюджет, 3 повтора;
  success/partial, violations, interventions, tokens, wall-clock, cost per success;
  LLM-judge только для субъективной части.

## Git и процесс

Коммиты, CRLF-шум и параллельные workstreams — `AGENTS.md` §7; правила
документации — `docs/README.md`. Здесь остаются только решения по текущим
задачам.

**Закрыто:** бюджет ожидания E2E-стека — 300 с при измеренной холодной
prod-компиляции ~105 с (`tests/e2e/test_reflex_worker_acceptance.py`,
`_SERVER_STARTUP_TIMEOUT_SEC`, коммит `0835467`); бюджет покрывает сборку
фронтенда с запасом. На 2026-12-28 UI в `make up`/E2E стартует в `--prebuilt`
по manifest свежести (`.web/.sisyphus-ui-build.json`, lock
`.web/.sisyphus-ui-build.lock`), устаревшая сборка собирается один раз с одним
retry на prerender `ECONNRESET`; Docker и `make reflex-run` остаются на legacy
`reflex run --env prod` (backend-only prebuilt-образ — backlog).

**Припарковано (процесс, не готовое правило):**
- После вердикта ревью «требует доработки» повторный проход идёт по диффу
  исправлений, а каждая новая находка закрывается regression-тестом, который
  падает на старом коде.
