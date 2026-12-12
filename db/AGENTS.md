# AGENTS.md — `db/`

SQL-контур: bootstrap → миграции → maintenance, ledger, retention,
backup/restore, роли release/runtime. Продуктовые инварианты финала и
DB-gate — корневой `AGENTS.md` (§3, §5); здесь — правила SQL-файлов и
эксплуатации. Устройство адаптеров — `docs/arch/src_agent_core_persistence.md`
и `docs/arch/src_infrastructure_persistence.md`.

## Раскладка и применение

- `db/`: `bootstrap/*.sql` → `migrations/<NNN_домен>/<порядок>_*.sql` →
  `maintenance/*.sql`. `bootstrap` создаёт только схему LangGraph;
  `app.*` — миграции; `maintenance` — retention и pg_cron.
- **LangGraph только в `langgraph`.** Копии таблиц в `public` — legacy:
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
  останавливает применение — нужна новая миграция. `maintenance/*.sql`
  применяется повторно.
- **Глобальный порядок.** Файлы применяются сортировкой путей, и новая
  миграция обязана сортироваться **после последней применённой**:
  `db_manager.sh` отклоняет вклинивание («Миграция вставлена перед уже
  применённой»). Домен для новой миграции выбирай с префиксом позже
  текущего максимума (пример: после `243_runs_required_credentials` — `250_*`).
  Приёмку миграции проверяй применением к **существующей** БД с живым
  ledger (`make.exe db-release`), а не только к свежей: свежая БД не
  ловит нарушение порядка.
- Раскладку проверяют `make.exe db-verify` и
  `tests/unit/infrastructure/test_db_inventory.py` (офлайн, без `sh`).
  На Windows без `sh` в PATH `make.exe db-verify` сам выполняет скрипт в WSL
  (`SISYPHUS_WSL_DISTRO`, по умолчанию `Ubuntu`); прямой вызов —
  `wsl.exe -d Ubuntu -e sh scripts/db/db_manager.sh verify-sql`.

## Retention и охлаждение

- retention-функции: `purge_terminal_run_events`,
  `purge_run_messages` (текст очереди запуска, сутки после redaction),
  `purge_inactive_conversations`, `purge_expired_sessions`,
  `purge_expired_password_reset_tokens`, `purge_expired_memories`,
  `purge_terminal_runs`, `purge_old_checkpoints`,
  `purge_mcp_call_events`, `purge_memory_events`,
  `purge_deleted_conversations` (tombstone удалённых разговоров, 30 дней),
  `purge_expired_notifications` (транспорт уведомлений, 30 дней).
- При занятом advisory-lock `010_retention.sql`, `030_versions_checkpoints.sql`
  и `050_notifications_retention.sql` возвращают `NULL` (проход не
  выполнялся), а `0`/N — число удалённых строк; `make db-cleanup` печатает
  NULL пустой ячейкой. `RETURN 0` остаётся только законным «чистить нечего».
- Advisory-ключи retention разведены: `010` — `(72401, 4–14)`, `030` —
  `(72401, 18–19)`, `050` — `(72401, 15)`. Worker (`21`/`22`) и release (`30`)
  живут в отдельных ключах, поэтому параллельные проходы не дают ложный
  «lock занят».
- Охлаждение — `maintenance/020_cooling.sql` (lz4-сжатие и индексы под
  retention).

## Эксплуатация

- **Production-политика:** `config/persistence.prod.toml` запрещает
  `allow_in_memory_fallback` и `auto_setup`; схему меняет
  `make.exe db-release` под advisory lock, UI/worker DDL не выполняют.
- **Роли release/runtime:** `sisyphus_migrator` делает DDL и LangGraph
  setup; `sisyphus_user` получает DML после release (`RUNTIME_DB_USER`).
  `app.schema_migrations` для runtime read-only; DDL от runtime должен
  падать с `permission denied`. Подробности и команды —
  `docs/arch/deployment.md`.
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
- `make.exe db-reset` удаляет volume — деструктивно, не запускай без
  явного запроса пользователя.
- Docker: `docker-compose.yml` — PostgreSQL 16 (`sisyphus_dev` /
  `sisyphus_user`, контейнер `sisyphus_postgres`); Phoenix — профиль
  `observability`, по умолчанию не поднимается.
