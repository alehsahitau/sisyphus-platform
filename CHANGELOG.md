# Changelog

Формат: записи о синках с живым Sisyphus и заметные изменения базы.
Источник провенанса — [ADR-0001](docs/adr/0001-engine-extraction.md).

## 2026-12-30 — Синк с Sisyphus `051bae45..1d809df4` (PR #15–#17), релиз `0.3.0`

- Версия платформы поднята до `0.3.0` (тег `v0.3.0`).
- Движок синхронизирован со срезом
  `051bae4503ab51624fdb4b5a52dcf6d3f8447073..1d809df42a46aa75a1d6b95e8804b76870b9048a`
  (PR #15 `feat/chat-agent-steps`, PR #16 `fix/quick-wins`, PR #17
  `feat/durable-async-subagents`; локальное дерево `e9533f2c` совпадает с
  `origin/main`). Продуктовые домены/экраны/тесты/доки источника (31 путь)
  не переносились; в `sync_rules.toml` добавлены исключения для Artifact
  Canvas/резюме-контекста, lifecycle-проверок артефактов и исторических
  материалов, адаптации под платформу и термины `artifact_refs` в лексиконе.
- Durable async subagents: `AsyncSubAgentSpec`/порт задач, middleware
  доставки исходов, домен и use cases фоновых задач, PostgreSQL-хранилище
  (`app.subagent_tasks`, `app.subagent_task_inputs`, миграция
  `357_subagent_tasks`), sandbox hardening/task scope/readiness, квоты,
  aging и учёт usage, уведомления `subagent_task_ready`, API/UI фоновых
  задач, SSE-поток запуска; синхронное делегирование и его тесты удалены.
- Compaction/контекст: ручное сжатие `/compact [focus]`, снимок контекста,
  usage ledger, инспектор контекста во вкладке «Параметры»; сохранены три
  вкладки инспектора и RU `plan_progress`.
- HITL/автономия/MCP: generic pre-action review с изолированным ревьюером
  (без CV-ревьюера), fail-closed учёт риска MCP в `evidence.risk`, ссылки на
  большие read-only MCP-ответы (`read_mcp_result_slice`), сохранение входов
  и `secret_refs` запуска до терминала; memory-only citations сохранены.
- UI/UX: редизайн шагов активности с безопасными превью и выборкой 3 из 12,
  вложения черновика (generic-экстрактор TXT/MD/CSV/PDF/DOCX, лимиты и
  санитизация, `FEATURES_COMPOSER_ATTACH=on`), Plotly-графики из fenced
  блоков, автоматизации/расписания/webhook-триггеры в настройках, обзор
  исследований и запланированных запусков на «Сегодня», честные подписи
  поддержки/запусков; платформенный нейтральный `context_ref` сохранён.
- Платформенные контракты сохранены: 10 CI jobs, Python 3.14.10, coverage
  floors, `module_size ≤1000`, порядок restore-drill, три вкладки
  инспектора, memory-only citations, агенты `assistant`/
  `support_assistant`/`research_assistant` и `platform.*`; обновлены
  `AGENTS.md`, `docs/arch/**`, `docs/user/**`, `docs/plans/**`,
  `docs/reference/events.md`, реестр `docs/README.md`; миграция 357
  согласована с `db/catalog.toml`, `account_data_registry` и seed
  account-data теста.
- Гейты: `make check` (8500 passed, coverage 84.29%), интеграционные тесты
  на свежей PostgreSQL (285 passed), `make test-ui` (58 E2E + browser-unit),
  `make audit` (deps/OSV/SBOM), `domain_trace --check` и
  `db_catalog --check` — зелёные; визуальные baseline пересняты на
  платформенном UI.

## 2026-12-28 — Синк с Sisyphus `7d9ff73d..051bae45` (19 коммитов), релиз `0.2.0`

- Версия платформы поднята до `0.2.0` (тег `v0.2.0`).
- Движок синхронизирован со срезом
  `7d9ff73dba0558b9f616c174641cdd2045b40497..051bae4503ab51624fdb4b5a52dcf6d3f8447073`
  (PR #14, ветка `feat/new-sisyphus-capabilities`; дерево совпадает с
  `origin/main` `fbb6e8bf10b1def9c3c6472e03584eeb18ec47dd`). Продуктовые
  домены/экраны/тесты/доки источника (73 пути) не переносились; в
  `sync_rules.toml` добавлены исключения, адаптации и термины лексикона
  (`cv_fact`, `skill_evidence`, `resume_docked`, `resume_version`).
- HITL 2.0: причина отказа `comment` доходит до модели (`Reject` message),
  история решений и квитанции (`ListDecisionHistoryQuery`,
  `GetProposalDecisionsQuery`), строгий `resume_payload` с проверкой
  `failed(runtime_contract)` без side effect, inline-форма отказа в чате и
  история решений в проверке/истории; миграция
  `354_hitl_edited_after_text` (`edited_after_text` остаётся в DTO/схеме,
  API отклоняет непустую правку `edited_after_text_not_allowed`, UI-формы
  правки нет).
- Citations (memory-only): `search_memory` — единственный allowlist-источник,
  закрытый ref `memory:<path>@rev<N>`, owner-scoped резолвер и проверка с
  общим кэшем/таймаутом, `GET /api/v1/citations/detail`, санитизация
  excerpt/label, лимиты, Evidence Drawer и чипы; citations сохраняются в
  `app.messages.metadata` (миграция `355_message_metadata`) текущей попытки
  без наследования прошлых и без раскрытия в share-срезе.
- UI/UX: rewrite последнего сообщения в новую ветку, per-chat черновики,
  постоянная колонка истории (брейкпоинт 105em), очередь/steer-подсказки,
  подробные квитанции решений, жалоба на проблему, humanized-подписи шагов
  и полный журнал запуска, markdown-списки/таблицы/блоки кода, распил
  маршрутов на `workspace/pages/*`; исправлена гонка переключения документов.
- LISTEN/NOTIFY и производительность: кэш каналов/принудительная сверка,
  `notify_runtime`/`pg_notify_listener`, probe `listen_notify_probe.py` и
  фоновый слушатель `phase4_load_probe.py`; memory workspace читает активную
  ревизию одним проходом без лишних S3/состояний, `count_pending` и
  выборочный snapshot; батчевая проверка citations; распилы
  `run_store_support.py` и `terminal_sequence.py`.
- Безопасность: guarded sync/async HTTP-транспорты и redirect-SSRF для
  пользовательских LLM, блокировка metadata/link-local даже при
  `allow_private`, недоверенный `delegated_task` с `call_id`, admission-gate
  speech, Secret Vault: минимум 12 символов и bounded display hint,
  редактирование секретов, проверки redirect/auth query params.
- Инфраструктура/DDL/E2E: prebuilt manifest свежести с lock и retry
  (`runtime/prebuilt.py`, `run.py --build-only/--prebuilt`), `scripts/dev/e2e_db.py`
  и `e2e_runner.py` (изолированная `sisyphus_e2e_*` со штатным release/drop,
  `TARGET`), harness с session-lock, собственными PID и логами/артефактами
  `.ui_tests`; обновлены Makefile, Dockerfile/.dockerignore, env-примеры,
  CI-контракты и `reflex.lock` (10 CI jobs сохранены); миграции `354`/`355`
  (356 `context_refs` исключена).
- Документация: обновлены `AGENTS.md`, `README.md`, `THIRD_PARTY_NOTICES.md`,
  `docs/user/**`, `docs/arch/**` (добавлен `src_application_citations.md`),
  `docs/plans/*`, `docs/audit/*`, `scripts/README.md`; добавлен контракт
  реестра документации `tests/contract/test_docs_registry.py`.
- Исключено как продуктовое: W2 вакансии, резюме/профиль/исходы/развитие,
  W4 артефакты, W5 `context_refs`/Docked Chat/anchors и миграция `356`,
  продуктовые аудиты/исследования/доки.

## 2026-12-11 — Genesis: вынос движка из Sisyphus

- База извлечена из `sisyphus@7db502093a25795eb3624a88c068d569ffa04711`
  (механизм fork-and-strip; см. ADR-0001).
- Продуктовый агент — нейтральный `assistant` (todo_list + think + memory +
  search, read-only ФС) + read-only `support_assistant`; namespace промптов
  `platform.*`; карьерные спеки/промпты/скиллы удалены, один скилл
  `structured-plan`.
- Карьерные домены удалены целиком (CV/резюме-варианты, вакансии, требования,
  опыт/episodes/skill-evidence, профиль-контакты, ATS/consistency, ingestion):
  application/domain/infrastructure/bootstrap + миграции
  `030/070/100/120/130/181/212/220` + каталог БД (50 → 37 таблиц).
- Переименования контракта: `vacancy_snapshot_id` → `context_ref`;
  `allow_cv_egress` → `allow_data_egress`; `career_tools` (поле контейнера) →
  `product_tools`; `RuntimeStatus.cv_backend` → `storage_backend`;
  `TOOL_CRITICALITY` переехал в `src/bootstrap/tools/tool_catalog.py`;
  таксономия памяти `career.*`/`job_search.*` → `task.*`/`communication.*`;
  `OnboardingStatus` упрощён до `registered/onboarded/skipped`.
- Ре-хоумы движковых механик из карьерных пакетов: HITL-бюджет
  (`resume_budget`) → `src/application/runs/budget.py`;
  `FetchedDocument`/`PublicWebPort`/SSRF-поиск → `src/application/search/*`;
  инструмент `fetch_public_document` → `src/bootstrap/tools/search_tools.py`.
- UI: экраны резюме/вакансий/профиля/концепций удалены; навигация 6 секций
  (хоткеи Alt+1,3,4,6,7,8); i18n-каталоги прунеды (−380 ключей) с сохранением
  паритета ru/en.
- Зависимости: удалены `pypdf`, `reportlab`, `pyasn1` (карьерные потребители
  исчезли); UI-образ больше не тянет Chromium.
- Зависимости, принятый риск (2026-12-12): `orjson 3.13.0` — транзитивная
  зависимость `langgraph-checkpoint-postgres`; патченного релиза не
  существует (адвайзори 2026-12-10, CVE-2026-111182/111186). Векторы
  требуют попадания атакующих JSON-байтов в процесс; здесь orjson
  обрабатывает только самописанные чекпоинты из собственной БД. Внесено в
  принятые риски аудита (`devtools/audit/osv.py`); пересмотр при выходе
  фикса upstream.
- Первый пуш базы: история публичного репозитория начинается с этого
  состояния (см. ADR-0001, п.6).

## 2026-12-18 — Синк с Sisyphus `e8f381b` (96 коммитов)

- Движок синхронизирован с `sisyphus@e8f381bb3eacd7a425edef854ad176d23df6bc20`
  (база выноса `7db5020`); прикладные карьерные домены, их UI/тесты/доки/скиллы
  не переносились. Платформенные переименования сохранены: `context_ref`,
  `allow_data_egress`, `product_tools`, `storage_backend`, таксономия памяти
  `task.*`/`communication.*`, namespace промптов `platform.*`, агенты
  `assistant`/`support_assistant` (+ системный `research_assistant`).
- Backend/runtime: API `/api/v1` (view-модели, write-ядро, Bearer-auth, CLI-токены
  и миграция `250_api_tokens`), фоновые исследования (`270_research_tasks`,
  системный `research_assistant`, UI-секция `research`), screening v1,
  context editing/critical rubric/tool search/skill disclosure, закрытые реестры
  кодов ошибок и локализация, HITL-квитанция `approval.resolved`, security/
  durability/perf-фиксы, `run_trace_id` (`260_run_trace_id`), graceful
  degradation entrypoints, sandbox-workspace (`src/infrastructure/sandbox`) и
  bench-контур (`devtools/bench`), coverage floors.
- UI: J1–J9 (след делегаций и шагов, markdown-карточка субагента, стриминг
  рассуждений, HITL-квитанция, вкладка плана todos в инспекторе, welcome с
  выбором агента из `DEFAULT_PRODUCT_SPECS`, поповер «Контекст» на подтверждённых
  целях через `context_ref`), live-sync web-клиента, секция `research`,
  CLI-токены в настройках; welcome visual-эталоны пересняты.
- Фреймворки (факт из `uv.lock`): Reflex `0.12.0`, deepagents `0.7.53`,
  langchain `1.7.0`, langchain-core `1.9.5`, langchain-openai `1.8.10`,
  langchain-anthropic `1.9.1`, langgraph `1.3.4`,
  langgraph-checkpoint-postgres `3.3.0`, openinference-instrumentation `0.1.86`,
  openinference-instrumentation-langchain `0.1.94`, `starlette` прямой
  зависимостью; добавлены `typings/`-тени, `REFLEX_SECRET_KEY`, обновлён
  `ty-baseline.json`.
- HR-аудит: код, комментарии, i18n, промпты, тесты, скрипты, конфиги и
  документация очищены от остатков карьерного домена и удалённых сущностей
  (`watch.*`/подписки, экспорт документов, legacy-метод Store и т.п.).
  Исторический провенанс остаётся только в ADR-0001 и genesis-записи выше.
- Skills: удалены `personal-agent`, `personal-orchestrator`, `ub-mode`,
  `context-tree-design`, `skill-engineer`; утилиты валидации перенесены в
  `.skills/tools/`; обновлены `AGENTS.md`, `context-map`, README и lock (21 skill).

## 2026-12-24 — Синк с Sisyphus `6b9693e7..a58fe821` (72 коммита)

- Движок синхронизирован с `sisyphus@a58fe82160d21de3b166321a4871c5e59c0d4e5e`
  (72 коммита после прошлых отсечек `6b9693e7`/`32b27719`); прикладные домены
  источника (career/outcomes/experience/profile/resume/vacancies), их спеки,
  скиллы, промпты, UI-экраны, миграции, доки и тесты не переносились;
  платформенные переименования и контракты сохранены. Правила синка
  (`devtools/sync/sync_rules.toml`) дополнены исключениями и лексиконом
  нового среза.
- Память v2: S3 content plane + PostgreSQL control plane
  (`memory_workspace_{state,revisions,events}`, `memory_inbox`,
  `memory_curation_jobs`, миграции `310`/`320`/`340`), удаление Memory v1,
  куратор с structured-output и авто-применением ревизий, inbox, пользовательские
  скиллы (`/skills/user/`), продуктовая библиотека из 2 файлов
  (`PRODUCT.md`/`MEMORY_AND_EVIDENCE.md`), `FILE_MEMORY_*` (мастер-флаг
  `false`), `InputFilesBackend` `/input/`, очистка `users/<id>/` и legacy
  `documents/<id>/` при удалении аккаунта.
- Чат/агенты/LLM: ветвление разговоров (`330_conversation_forks`,
  `fork_turn`/fork store/fork context), метаданные и идентичность моделей,
  decision models (router fail-open, auto-mode fail-closed allowlist,
  TypeSafe/OpenAI/Google classifiers, runtime kill-switch/бюджет),
  usage-учёт субагентов и `checkpoint_durability`, контекстный бюджет,
  промпты/регистры `platform.*`, системная ephemeral-спека `memory_curator`;
  `langchain-typesafe`, `langchain-google-genai`, `python-dotenv` добавлены,
  `pyasn1`/`pypdf`/`reportlab` не возвращались.
- Наблюдаемость/сеть/хранилище: сквозной trace accept→worker→finalize и
  `run.trace_parent` (`300`), CA/endpoint/privacy/маскирование и отклонение
  нулевых trace/span id, корреляция логов и usage ledger; единый body-limit и
  JSON-конверт ошибок, `http_factory`, MCP DNS-rebinding pinning, лимиты
  поиска/public_web, S3-бэкенды памяти/inbox/skills/product и `RuntimeEnvConfig`
  dotenv/секреты; фиксированная схема `langgraph` и удаление in-memory fallback.
- БД/сборка: `274_langgraph_indexes`, `300`/`310`/`320`/`330`/`340`,
  `060_retention_lag` с платформенными зонами, `schema_perf.py`, retention
  parity; `make build`/`stand-build`, `memory-worker` как куратор, общий
  `StorageConfig` для ops; `devtools.sync` и CI 10 job-ов сохранены.
- UI: общий редизайн (design/surfaces/appearance, композер/лента/HITL/инспектор,
  fork UI, память и пользовательские скиллы, shortcuts, research), RU/EN
  паритет 1100 ключей (удалены мёртвые и устаревшие ключи), 3 вкладки
  инспектора, RU `plan_progress`, `context_ref`, агенты
  `assistant`/`support_assistant`/`research_assistant`; продуктовые экраны и
  маршруты отсутствуют, visual-эталоны `chat-welcome-*` пересняты на
  платформенном UI.
- Аудит: `parse5` обновлён до 8.1.1 через override `reflex.lock` (CVE-2026-133245);
  `pillow 13.0.0` (dev-зависимость визуальных тестов) принят как риск
  CVE-2026-137940/GHSA-rr9w-vmjp-9cg9: фикса нет, ImageMath-вектор требует
  недоверенного TIFF, тесты сравнивают только собственные PNG (запись в
  `devtools/audit/osv.py` и pip-audit ignore).
- Документация: обновлены `AGENTS.md`, `README.md`, `docs/README.md`,
  `docs/arch/**`, `docs/user/**`, `docs/plans/plan.md`; добавлен
  `docs/arch/src_agent_core_memory.md`; заявленный TTL 3 дня для
  `users/<id>/input/` описан честно (автоматический sweeper пока не
  реализован — открытый долг в `docs/plans/plan.md`).

## 2026-12-21 — Синк с Sisyphus `977243c..6b9693e7` + remote-only `32b27719`

- Движок синхронизирован с локальной линией источника
  `977243c9bcfee548619848d312014c7d05eb402a..6b9693e7` (27 коммитов, включая
  `6b9693e7` — внутренний MCP-шлюз и объединение чата) и remote-only коммитом
  `32b27719` (шкала TYPE и локализованные подписи экспорта); ветки источника
  разошлись на общем предке `ffb73781`. Платформенные переименования и
  контракты сохранены; прикладные домены, спеки, скиллы, промпты и UI-экраны
  исходного продукта, не входящие в платформу, не переносились; 16 CRLF-файлов
  источника — шум и проигнорированы.
- Toolchain и CI: Python 3.14.10 — единственный поддерживаемый
  (`requires-python >=3.14,<3.15`), `uv sync --locked`, `uv` 0.14.0,
  `ruff` 0.17.8 (target `py314`), `ty` 1.5.0 strict full-scope
  (`src tests scripts devtools/audit`) как обязательный blocking type-check;
  `mypy`/`typings/`/`ty-baseline.json` удалены; CI — 10 job-ов (`gate`,
  `ty`, `devtools-agent`, `coverage`, `db-gate`, `coverage-db`,
  `restore-drill`, `browser-acceptance`, `audit`, `schema`) с матрицей до
  3.14.10; сохранены sha256 checkout, coverage floors, порядок
  `restore_drill` `restore → release → replay → verify` и digest-ы образов
  (Python 3.14.10, uv 0.14.0, nginx 1.28, Phoenix v23.2.0 и др.).
  Добавлены политика размера модулей `scripts/quality/module_size.py`
  (порог 1000 строк, `MONOLITHS` пуст, паттерны распила), общие примитивы
  `scripts/quality/_common.py` и `scripts/_bootstrap.py`, `sqlglot`-проверка
  SQL `scripts/db/sql_syntax.py`, observability lint L1/L2/L3.
- Агентное ядро: внутренний in-process MCP-шлюз `InternalMCPGateway` со
  scoped-наборами платформенных `assistant`/`support_assistant`/
  `research_assistant` и canonical-именами; deferred-раскрытие инструментов
  через скилл `structured-plan` (`include_tools`) и гибридный
  `McpToolSearchMiddleware` (bind/native), `DeferredToolGateMiddleware`,
  защита `native_tool_search` от metadata/config; `required_tools` explicit
  wins; `LoopGuardMiddleware` — порог 10 накопительных точных вызовов,
  `tool_call_limit=200`, первая блокировка восстановима, вторая даёт
  `degraded(stuck_loop)`; канонический ACI-envelope
  `application/shared/envelope.py`; `binding_generation` в реестре;
  `prompt_trace_context` на live-пути (`prompt.name`/`prompt.version`).
- Backend/runtime: типизированный `AppContainer` (application-порты,
  `SpeechTranscriptionService`/`SpeechTranscriptionPort`) и ленивые
  `api_app`/`auth_app`; батчевые порты (`get_many`, `expire_pending_many`,
  `list_run_ids_with_pending`), `heartbeat_status` одним `UPDATE RETURNING`,
  единый `message_redaction.py`, общий `run_metrics_sql.py`,
  `resume_payload`-слияние бюджета в `finalize` (без `save_resume_budget`);
  выделенный browser loop и `RecoveringSelectorEventLoop`/self-pipe на
  Windows, TTL-кэши каталога MCP (5 с) и discovery; observability:
  accept-спан и `log_context` на auth-маршрутах, `/readyz` проверяет
  worker-контур; контракт хранения/ротации логов в `deployment.md`.
- БД: миграции `271_run_status_indexes`, `272_run_metrics_timing` (claim/
  finalize/checkpoint-метрики) и `273_redundant_indexes` (безопасный no-op
  для отсутствующего индекса); `060_retention_lag.sql` с read-only
  `maintenance.retention_lag()` по 15 возрастным зонам платформы, срез
  `checkpoints_threads` и `checkpoint_orphan_rows`; repeatable-ledger
  `app.maintenance_migrations` с checksum, `db-cleanup` печатает
  `result=<N|lock_busy> duration_ms=<ms>`, `db-verify` проверяет синтаксис
  SQL через `sqlglot`.
- UI: `config/ui.toml`/`UiConfig` получил `LetterSpacing`, геометрию
  `LAYOUT`/`COMPONENTS`/`TYPE`; шкала TYPE только через токены; распилы
  `chat/components`, `workspace/components/{settings,shell}`, `workspace/state.py`,
  `projection/chat.py` и `run_repository_postgres.py` сохранены фасадами;
  `chat/wire.py` + `timeline`/`streaming_text`, `assets/visible-poll.js`,
  `assets/anchors.{js,css}`, общий `BodyLimitMiddleware`; переключатель
  агентов скрыт при одном варианте (`show_agent_switcher`), платформенный
  каталог — `assistant` + `support_assistant` при включённом флаге;
  нейтральные стартеры `plan`/`memory`/`web` заполняют черновик из i18n;
  три вкладки инспектора, RU `plan_progress` = «Готово {done} из {total}
  шагов», локализованные подписи экспорта из `32b27719`.
- Документация: обновлены `AGENTS.md`, `README.md`, `docs/arch/**`,
  `docs/plans/plan.md`, реестр `docs/README.md`, `THIRD_PARTY_NOTICES.md`;
  удалён закрытый план `docs/plans/workspace_state_split.md` и устаревший
  отчёт о миграции Python 3.14; провенанс источника — только
  ADR-0001/эта запись.

## 2026-12-18 — Догон Sisyphus `e8f381b..977243c` (7 коммитов)

- Движок синхронизирован с `sisyphus@977243c9bcfee548619848d312014c7d05eb402a`
  (7 коммитов после `e8f381b`); прикладные домены источника, не входящие в
  платформу, не переносились, платформенные переименования сохранены.
- Sandbox-воркеры: декларативные `code_worker`, `data_analyst`, `doc_analyst`
  и benchmark-only `integration_worker` (`src/agent_core/registry/workers.py`,
  промпты `prompts/system/subagents/workers/*.md`), подключение к продуктовым
  спекам при активном sandbox (`build_agent_stack` → `sandbox_workers.py`),
  проброс `AgentCapabilities.allow_shell_execute` в `AgentToolPolicyMiddleware`
  субагента; typed-tools `run_playwright`, `inspect_dataset`/`query_dataset`/
  `render_chart`/`export_table`, `extract_document_text`/`search_document` с
  base64-runner и path guard (`sandbox_runner.py`), provenance
  `untrusted_data`; критичность/HITL-исключения в `tool_catalog.py`.
- Веб и benchmark-контур: фабрика `web_access.py` (поиск и SSRF-safe чтение
  страниц), generic `web_search`/`fetch_page` (`web_tools.py`), алиасы имени
  поискового инструмента, PinchBench wrapper v2, адаптеры/окружения GAIA2 и
  tau2, CLI-шимы `gws`/`gh`, dev-UI на одном порту; sandbox-образ получил
  Chromium/Node/Git и data/doc-пакеты.
- Документация (`docs/arch`) и тесты обновлены;
  `tests/unit/infrastructure/test_tracing_local_content.py` проверяет
  локальный профиль Phoenix.
