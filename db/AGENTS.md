# AGENTS.md — `db/`

SQL-контур: bootstrap → миграции → maintenance, ledger, retention,
backup/restore, роли release/runtime. Продуктовые инварианты финала и
DB-gate — корневой `AGENTS.md` (§3, §5); здесь — правила SQL-файлов и
эксплуатации. Устройство адаптеров — `docs/arch/src_agent_core_persistence.md`
и `docs/arch/src_infrastructure_persistence.md`.

## Раскладка и применение

- `db/`: `bootstrap/*.sql` → `migrations/<NNN_домен>/<порядок>_*.sql` →
  `maintenance/*.sql`. `bootstrap` создаёт только схему LangGraph;
  `app.*` — миграции; `maintenance` — retention, lag-срез и pg_cron.
- **LangGraph только в `langgraph`.** Имя схемы зафиксировано константой
  `LANGGRAPH_SCHEMA = 'langgraph'` (`src/agent_core/persistence/schema.py`);
  переключателя схемы в env/конфиге нет, `search_path` — всегда
  `langgraph,public`. Копии таблиц в `public` — legacy:
  миграция `183_public_schema/010_drop_public_langgraph_copies.sql` удаляет
  пустые копии (и таблицы версий) и останавливается, если в копии есть строки;
  `maintenance/040_drop_public_langgraph_copies.sql` повторяет очистку после
  restore drill (maintenance применяется повторно). Startup приложения
  fail-closed проверяет `to_regclass('public.checkpoints')` и
  `to_regclass('public.store')` **при открытии пула** (до bind MCP/provisioning)
  и не стартует при копии. Runtime-роль:
  `ALTER ROLE <runtime> IN DATABASE <db> SET search_path = langgraph, public;`;
  DSN `options` не должен переопределять `search_path`.
- Bootstrap и миграции учитываются в `app.schema_migrations` по SHA-256:
  повторный `db-setup` их пропускает; изменённый применённый файл
  останавливает применение — нужна новая миграция. `maintenance/*.sql` —
  repeatable-миграции: `db_manager.sh cron`/`db-release` ведёт
  `app.maintenance_migrations(path, checksum, applied_at, applied_count)`;
  неизменённый файл пропускается, новый или изменённый checksum применяется
  той же транзакцией, что и запись версии (`applied_count` растёт). Удалённый
  записанный maintenance-файл останавливает `cron`; сама функция по-прежнему
  обязана быть идемпотентной (`tests/integration/test_db_maintenance_ledger.py`,
  `test_db_maintenance_idempotent.py`).
- **Глобальный порядок.** Файлы применяются сортировкой путей, и новая
  миграция обязана сортироваться **после последней применённой**:
  `db_manager.sh` отклоняет вклинивание («Миграция вставлена перед уже
  применённой»). Домен для новой миграции выбирай с префиксом позже
  текущего максимума (пример: после `273_redundant_indexes` — `274_*`).
  Приёмку миграции проверяй применением к **существующей** БД с живым
  ledger (`make.exe db-release`), а не только к свежей: свежая БД не
  ловит нарушение порядка.
- Раскладку и синтаксис SQL проверяют `make.exe db-verify`
  (`scripts/db/db_manager.sh verify-sql`): `scripts/db/sql_syntax.py` разбирает
  все управляемые файлы `db/` офлайн через `sqlglot` (диалект PostgreSQL,
  dev-зависимость); PL/pgSQL-блоки и неподдерживаемые DDL-конструкции sqlglot
  разбирает как `Command`, поэтому их семантику по-прежнему доказывает
  применение к живой БД в CI job `schema`. `setup` также запускает парсер,
  если `scripts/db/sql_syntax.py` есть в корне. Раскладку дополнительно
  проверяет `tests/unit/infrastructure/test_db_inventory.py` (офлайн, без `sh`).
  На Windows без `sh` в PATH `make.exe db-verify` сам выполняет скрипт в WSL
  (`SISYPHUS_WSL_DISTRO`, по умолчанию `Ubuntu`); прямой вызов —
  `wsl.exe -d Ubuntu -e sh scripts/db/db_manager.sh verify-sql`.

## Retention и охлаждение

- retention-функции: `purge_terminal_run_events`,
  `purge_run_messages` (текст очереди запуска, сутки после redaction),
  `purge_inactive_conversations`, `purge_soft_deleted_conversations` (7 дней
  после удаления), `purge_expired_sessions`,
  `purge_expired_password_reset_tokens`, `purge_terminal_runs`,
  `purge_old_checkpoints`, `purge_orphan_checkpoint_rows`,
  `purge_mcp_call_events`, `purge_revoked_api_tokens`,
  `purge_deleted_conversations` (tombstone удалённых разговоров, 30 дней),
  `purge_expired_notifications` (транспорт уведомлений, 30 дней). Старые
  срабатывания триггеров (`app.trigger_runs`, 180 дней) удаляются тем же
  проходом `purge_terminal_runs`.
- **Файловая память** (`app.memory_workspace_state`,
  `app.memory_workspace_revisions`, `app.memory_inbox`,
  `app.memory_workspace_events`, `app.memory_curation_jobs`; миграции
  `310_memory_workspace`/`320_memory_curator`) хранит в PostgreSQL только
  control plane без контента: контент — Markdown в S3 (`users/<id>/...`).
  Отдельной SQL purge-функции для памяти нет: ревизии чистит прикладной
  `MemoryWorkspaceService.cleanup_history` (последние 20 и не старше 90 дней,
  активная не удаляется), строки control plane удаляются каскадом с аккаунтом,
  а S3-префикс `users/<id>/` (memory/inbox/skills/input/staging) и legacy
  `documents/<id>/` — best-effort очисткой аккаунта. Старые таблицы Memory v1
  удалены миграцией `340_memory_v1_drop`, а SQL-функции
  `purge_expired_memories`/`purge_memory_events` — `DROP FUNCTION` в
  `010_retention.sql`.
- **Куратор скиллов** (`app.skill_curator_state`, `app.skill_curation_jobs`,
  `app.skill_proposals`; миграция `349_skill_curator`) — control plane без
  контента: JSON предложений и снимки `SKILL.md` живут в S3 под
  `users/<id>/skill_proposals/`, `skills_history/`, `skills_staging/`.
  `349` расширяет CHECK `app.notifications` видами `skill.proposal_ready` и
  `skill.auto_applied` (артефакт `skill_proposal`) и не добавляет SQL-retention:
  строки удаляются каскадом/явно при удалении аккаунта, staging чистит сервис.
- **SmartSteerTriage** (`app.steer_branch_proposals`; миграция
  `350_smart_steer_triage`) — pending-предложение отдельной ветки без
  автозапуска: текст хранится до решения владельца и очищается CAS-переходом
  (`decided_at`); строки удаляются каскадом от аккаунта/разговора/запуска,
  отдельной SQL-retention нет (`1 day after run` не применяется).
- **CognitiveGearshift** (`351_gearshift`) — колонки `app.runs.requested_model`/
  `requested_reasoning`/`gearshift_gear` (CHECK `''|low|standard|high`): requested
  выбор отделён от resolved `model`/`reasoning`, backfill существующих строк из
  resolved-значений; новых таблиц/индексов и SQL-retention нет.
- **AdaptiveAutonomy** (`352_autonomy_mode`) — таблица
  `app.user_autonomy_settings` (`user_id` PK → `app.users` `ON DELETE CASCADE`,
  `mode ∈ {manual, high, unattended}`) и колонки `app.decisions.actor_kind`/
  `autonomy_mode`/`autonomy_outcome` с CHECK согласованности (`user` → NULL,
  `autonomy` → `high|unattended` + `silent_execute`). Старые решения получают
  `actor_kind='user'`; новых индексов и SQL-retention нет, строка настроек
  удаляется каскадом с аккаунтом.
- **SpeculativeFork** (`353_fork_groups`) — `app.fork_groups` (предложение или
  спекулятивная группа, `source_run_id` UNIQUE, `adjudication` JSONB без текстов)
  и `app.fork_group_branches` (две read-only ветки, `adopted_at` скрывает их до
  выбора); `app.runs.execution_class` расширен значением `speculative_fork`.
  Строки удаляются каскадом от аккаунта/исходного разговора; отдельной
  SQL-retention нет.
- **HITL-правка после approve** (`354_hitl_edited_after_text`) — колонка
  `app.decisions.edited_after_text TEXT NOT NULL DEFAULT ''` с CHECK
  `(decision = 'approve' OR edited_after_text = '')`: итоговый текст при approve
  с правкой, пусто — approve без правки. Новых таблиц, индексов и SQL-retention
  нет: строка решения уходит каскадом от предложения/аккаунта.
- **Metadata сообщения** (`355_message_metadata`) — колонка
  `app.messages.metadata JSONB NOT NULL DEFAULT '{}'` с CHECK
  `jsonb_typeof(metadata) = 'object'`: единый объект машинных метаданных
  (`citations` и машинные ссылки) без текста/PII. Новых таблиц, индексов и
  SQL-retention нет: строка уходит вместе с сообщением.
- **Фоновые задачи саб-агентов** (`app.subagent_tasks`,
  `app.subagent_task_inputs`; миграция `357_subagent_tasks`) — статус, поколения,
  доставка и пробуждение родителя; инструкции поколений — PII. `357` расширяет
  виды `app.conversations` (`subagent`), `app.runs.execution_class`
  (`subagent`/`subagent_followup`) и `app.notifications` (`subagent_task_ready`,
  артефакт `subagent_task`); строки удаляются явно при удалении аккаунта
  (inputs — каскадом от задачи), без отдельной SQL-retention; скрытый
  `subagent`-разговор не чистится `purge_inactive_conversations`.
- В `db/maintenance/` шесть файлов: `010_retention`, `020_cooling`,
  `030_versions_checkpoints`, `040_drop_public_langgraph_copies`,
  `050_notifications_retention`, `060_retention_lag`. Все они — repeatable
  с checksum в `app.maintenance_migrations`: `cron`/`db-release` пропускает
  неизменённые и переприменяет изменённые файлы (`make db-status` показывает
  `maintenance_versions`); функции обязаны быть идемпотентными
  (`tests/integration/test_db_maintenance_idempotent.py`), ledger проверяет
  `tests/integration/test_db_maintenance_ledger.py` на одноразовой БД.
- При занятом advisory-lock `010_retention.sql`, `030_versions_checkpoints.sql`
  и `050_notifications_retention.sql` возвращают `NULL` (проход не
  выполнялся), а `0`/N — число удалённых строк. `make db-cleanup` печатает
  `result=<N|lock_busy> duration_ms=<ms>`: `NULL` отображается как `lock_busy`,
  поэтому занятый lock отличим от `0`, а длительность считается по
  `clock_timestamp()`. Контракт функций (`NULL` при занятом lock) сохранён;
  `RETURN 0` остаётся только законным «чистить нечего».
- `maintenance.retention_lag()` (`060_retention_lag.sql`) — read-only
  `STABLE`-функция без advisory-lock: возвращает `zone`, `eligible_count`,
  `oldest_eligible_at`, `lag_seconds` по 11 возрастным retention-зонам
  `010/030/050`, `checkpoints_threads` (единица — тред, а не строка) и
  `checkpoint_orphan_rows` (без возраста). Условия и интервалы совпадают с
  `purge_*`; при изменении retention-условий обновляй и функцию. Parity
  `eligible_count`/`oldest` с реальным числом удаляемых строк проверяет
  `tests/integration/test_retention_parity.py` (составные зоны
  checkpoint-тредов исключены явно); unit-тест сверяет интервалы с дефолтами.
  Команда `sh scripts/db/db_manager.sh retention-lag` печатает backlog по зонам
  (`ORDER BY zone`) и не меняет данные; `060` должен быть применён
  (`make db-cron`/`db-release`) до её использования.
- Advisory-ключи retention разведены: `010` — `(72401, 4–14, 20)`, `030` —
  `(72401, 18–19)`, `050` — `(72401, 15)`. Worker (`21`/`22`) и release (`30`)
  живут в отдельных ключах, поэтому параллельные проходы не дают ложный
  «lock занят».
- Охлаждение — `maintenance/020_cooling.sql` (lz4-сжатие и индексы под
  retention).

## Эксплуатация

- **Production-политика:** `config/persistence.prod.toml` запрещает
  `auto_setup`; схему меняет `make.exe db-release` под advisory lock, UI/worker
  DDL не выполняют. In-memory fallback удалён: недоступная БД останавливает
  bootstrap (`PersistenceUnavailableError`), `create_in_memory_persistence()` —
  только явный тестовый helper. Схема LangGraph фиксирована (`langgraph`).
- **Роли release/runtime:** `sisyphus_migrator` делает DDL и LangGraph
  setup; `sisyphus_user` получает DML после release (`RUNTIME_DB_USER`).
  `app.schema_migrations` и `app.maintenance_migrations` для runtime
  read-only; DDL от runtime должен падать с `permission denied`. Подробности
  и команды — `docs/arch/deployment.md`.
- **Backup/restore:** `make.exe db-backup` (custom-format + checksum) и
  `make.exe db-restore FILE=<dump>` с явным подтверждением. В compose-режиме
  restore перезаписывает БД стенда (`--clean --if-exists`); для restore drill
  задайте `DB_MODE=direct` и `RESTORE_DATABASE_URL` отдельной БД. Drill в
  отдельную БД — часть DoD релиза.
- **Три контура БД.** Runtime — psycopg + явный SQL; schema — versioned
  SQL/ledger; ops — release, backup/restore, readiness, retention. Выбор
  ORM или мигратора не доказывает production-готовность: надёжность
  определяется lifecycle. Решение не переезжать на ORM/Alembic и условия
  пересмотра — `docs/arch/src_infrastructure_persistence.md`.
- **Read-only замер планов.** `scripts/ops/schema_perf.py` выполняет только
  `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` для readiness/checkpoint/store/
  retention SELECT в read-only соединении; DSN только
  `SCHEMA_PERF_DATABASE_URL` или `--dsn` (`DATABASE_URL` не читается), JSON
  помечен `synthetic: true`, p50/p95 по `--repeats`, `--max-p95-ms` даёт exit 1;
  ошибки санитизируются (`scripts._errors`), записи в БД нет.
- `make.exe db-reset` удаляет volume — деструктивно, не запускай без
  явного запроса пользователя.
- Docker: `docker-compose.yml` — PostgreSQL 16 (`sisyphus_dev` /
  `sisyphus_user`, контейнер `sisyphus_postgres`); Phoenix — профиль
  `observability`, по умолчанию не поднимается.
