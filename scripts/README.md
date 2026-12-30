# `scripts/` — CLI-инструменты репозитория

Папка операторских команд: то, что запускается до появления приложения
(миграции, restore), вне его (гейты, замеры) или поверх внешних CLI
(`sh`, `psql`, `pg_dump`). Продуктовый код живёт в `src/`, здесь — обвязка.

**Правило:** новый скрипт кладётся в группу, а не в корень `scripts/`. В корне
остаются только `__init__.py`, общий санитайзер `_errors.py`, bootstrap
`_bootstrap.py` и общий модуль статистики/имён checkpoint-хранилища `_stats.py`.
Группа отвечает на вопрос «кто владелец и какой контур», а не «на чём написано»:
`.sh` и `.sql` живут рядом с `.py` той же группы.

## Группы

| Группа | Скрипт | Назначение | Кто вызывает |
|---|---|---|---|
| `db/` | `db_manager.sh` | Применение SQL-ledger: bootstrap → migrations → maintenance (файлы через `find` + `LC_ALL=C sort`), `verify-sql`, `cleanup`, `status` | `Makefile` (`DB_MGR`: 8 целей), `db_release.py`, `dev_stack.py` |
| `db/` | `db_release.py` | Сериализованный release: advisory lock `(72401, 30)`, ledger, LangGraph setup, гранты runtime; ошибки санитизированы через `scripts._errors` | `Makefile db-release`, CI (`db-gate`, `restore-drill`, `browser-acceptance`), `Dockerfile` (образ `migrate`), `restore_drill.py` |
| `db/` | `db_catalog.py` | Сверка `db/catalog.toml` ↔ SQL ↔ документы | `tests/contract/test_db_catalog.py`, `--check` вручную |
| `db/` | `db_upgrade_smoke.py` | Smoke «схема N-1 + данные → последняя миграция», проверка ledger | CI (job `schema`, `restore-drill`) |
| `db/` | `sql_syntax.py` | Синтаксическая проверка SQL (`sqlglot`) и проверка каталога миграций | `db_manager.sh verify-sql`, CI (`schema`) |
| `db/` | `db_backup.sh` | `pg_dump` custom-format + `sha256` | `Makefile db-backup`, `restore_drill.py` |
| `db/` | `db_backup_prune.sh` | Retention копий по `SISYPHUS_BACKUP_RETENTION_DAYS` | `Makefile db-backup-prune`, `db_backup.sh` |
| `db/` | `db_restore.sh` | `pg_restore` + обязательный replay удалений; без парного `<dump>.sha256` отказывает (opt-in `SISYPHUS_ALLOW_UNVERIFIED_RESTORE=1`) | `Makefile db-restore`, `restore_drill.py` |
| `db/` | `replay_deletions.py` | Повтор удалений из внешнего `deletions.jsonl` после restore/PITR; dotenv стенда читается до DSN, пул — общий `postgres_pool` | `db_restore.sh`, `restore_drill.py` |
| `db/` | `restore_drill.py` | Drill: seed A/B → backup → restore → release → replay → проверки | `Makefile db-restore-drill`, CI (`restore-drill`) |
| `ops/` | `secrets.py` | Шифрование секретов env-файлов (`enc:`): статус, encrypt, decrypt; значения не печатаются | оператор, CI (`status`) |
| `ops/` | `rotate_secrets_kek.py` | Ротация KEK Secret Vault: перевыпуск `wrapped_dek`/`kek_version` батчами (`--from-version`/`--to-version`, `--dry-run`), без перешифрования значения; ключи/DSN не печатаются | оператор (runbook ротации KEK) |
| `ops/` | `checkpoint_metrics.py` | Read-only замер checkpoint LangGraph: строки, байты, p50/p95 | `Makefile db-checkpoint-metrics` |
| `ops/` | `schema_perf.py` | Read-only `EXPLAIN (ANALYZE, BUFFERS)` latency планов readiness/checkpoint/store/retention: p50/p95, `synthetic: true`, порог `--max-p95-ms`; DSN только `SCHEMA_PERF_DATABASE_URL`/`--dsn` | оператор, приёмка latency (make-цели нет) |
| `ops/` | `model_capabilities.py` | Read-only скаутинг reasoning: `/models`, `/api/show`, `model.profile`, ручные `[capabilities.*]` | `Makefile model-capabilities` |
| `ops/check_test_dsn.py` | проверка `SISYPHUS_TEST_DATABASE_URL` перед DB-gate | `make check-db` |
| `ops/` | `durability_probe.py` | Read-only durability: репликация, архив, бэкап, сессии, autovacuum | `Makefile db-health`, `production_preflight.py` |
| `ops/` | `phase4_triggers.py` | Триггеры фазы 4 (ADR-DB-001) и приём внешних метрик | `Makefile phase4-triggers`, `phase4_load_probe.py` |
| `ops/` | `production_preflight.py` | Preflight HA/PITR: env + `pg_settings` + durability, `ready`/`blocked` | runbook `docs/arch/deployment.md` (make-цели нет) |
| `ops/` | `storage_init.py` | Идемпотентно создать общий S3-бакет и проверить отсутствие опасного `Expiration`-lifecycle над `users/`/`product/`; `--check` без записи; опасное правило — ненулевой код и без молчаливой правки lifecycle | `compose.prod-like.yml` (one-shot `storage-init`), оператор |
| `ops/` | `storage_probe.py` | Put/get/delete не-PII пробника: доступность и права S3 | оператор, приёмка стенда |
| `ops/` | `product_memory_sync.py` | Идемпотентно синхронизировать продуктовую Markdown-память (`src/agent_core/memory/library/`: `PRODUCT.md` и `MEMORY_AND_EVIDENCE.md`) в S3-префикс `product/`; `--check` без записи | оператор, релизный стенд |
| `ops/` | `sandbox_ops.py` | Readiness-гейт, инвентаризация, TTL-очистка (`reap [--dry-run]`) и `cleanup-user` для sandbox-workspace без вывода сырого `user_id` | оператор, cron/systemd timer, runbook `docs/arch/src_infrastructure_sandbox.md` |
| `load/` | `graph_load.py` | Нагрузка реального графа с fake-LLM, замер checkpoint | runbook `docs/arch/deployment.md` |
| `load/` | `phase4_load_probe.py` | Probe polling QPS и ожидания пула; при `LISTEN_NOTIFY_ENABLED=true` — с фоновым слушателем | runbook `docs/arch/deployment.md` |
| `load/` | `listen_notify_probe.py` | Probe LISTEN/NOTIFY: notify→wake p50/p95, пробуждения/сверки, reconcile follower и disabled/degraded fallback; JSON `synthetic`/`blocked` | оператор, замер перед включением LISTEN/NOTIFY |
| `load/` | `load_executor.py` | Fake-executor load-стенда: lease/claim/finalize остаются продуктовыми | `compose.loadtest.yml` |
| `load/` | `load_stand.py` | Генератор очереди и метрики queue wait/throughput | `compose.loadtest.yml` |
| `quality/` | `semantic_noise.py` | N1/N2/N4/N9: ссылки, блоки комментариев, логи, маркеры | `Makefile check`, CI (`gate`), `pre_commit.sh` |
| `quality/` | `observability_lint.py` | L1 `FATAL` вне allow-list (error); L2 `except` без лога и `noqa` (warning; импортированные logging-helper'ы учитываются, смешанный набор с реальной ошибкой остаётся L2); L3 контрольный поток без лога и `contextlib.suppress` без `noqa` (warning) | `Makefile check`, CI (`gate`), `pre_commit.sh` |
| `quality/` | `coverage_floors.py` | Нижние пороги покрытия 75% по критическим пакетам (`runs`, `approvals`, `domain`, `http`, `masking`, `projection`) из `coverage.json`: exit 1 при нарушении порога или отсутствии пакета, exit 2 при нечитаемом/некорректном отчёте | `Makefile coverage`, `Makefile coverage-db`, CI (`coverage`, `coverage-db`) |
| `quality/` | `ruff_policy.py` | Политика подавлений `PLC0415`/`S608` (AST + `tokenize`) | `Makefile policy-check` (внутри `check`), CI (`gate`), `tests/unit/test_ruff_policy.py` |
| `quality/` | `module_size.py` | Политика размера модулей `src/`: порог 1000 строк, `MONOLITHS` с потолками и паттернами распила (M1–M4) | `Makefile policy-check` (внутри `check`), CI (`gate`), `tests/contract/test_module_size.py`, `tests/unit/test_module_size.py` |
| `quality/` | `domain_trace.py` | Обёртка над `devtools.sync.domain_trace`: предметная лексика, исключённые пути и мёртвые ключи `[components]` `config/ui.toml`; провенанс — в `sync_rules.toml` | `Makefile check`, CI (`gate`), полный режим `pre_commit.sh`, `make sync-domain-trace` |
| `quality/` | `project_structure.py` | Read-only карта `src/`: пакеты и LOC, граф импортов, метрики Martin, циклы, нарушения слоёв, недостижимые модули | агент или оператор вручную |
| `quality/` | `pre_commit.sh` | Быстрый гейт; `--staged` — режим git-хука | `Makefile check-fast`, git-хук `pre-commit` |
| `quality/` | `install_hooks.py` | Установка и проверка git-хука | `Makefile hooks-install`, `hooks-check` |
| `dev/` | `dev_stack.py` | Локальный стек: postgres → phoenix → worker → UI с остановкой дерева; UI собирается по manifest и запускается `--prebuilt`; логи в `logs/` | `Makefile up`, `--check` по документации |
| `dev/` | `lan_run.py` | Явный opt-in запуск prod-режима UI на `0.0.0.0` с LAN-origin в CORS и не-Secure cookie для доступа с телефона в локальной сети | `Makefile lan-run` |
| `dev/` | `e2e_db.py` | Изолированная E2E-БД: target/admin DSN, уникальное имя `sisyphus_e2e_<pid>_<hex>`, guard против dev, `CREATE`/`DROP ... WITH (FORCE)`, `scrub_db_env` и штатный release | `e2e_runner.py`, `tests/e2e/_harness.py` |
| `dev/` | `e2e_runner.py` | Запуск E2E по `TARGET` (`nodeid` или `-k expr`) с `--require-ui`; целевой DSN из `SISYPHUS_E2E_DATABASE_URL` или временная БД по `SISYPHUS_E2E_ADMIN_URL` с release/drop; без обоих env — skip/fail без fallback на dev | `Makefile test-ui`, `Makefile test-ui TARGET=...` |
| `dev/` | `sandbox_ctl.py` | Подготовка (`prepare`) и очистка (`prune`) sandbox-workspace: Docker-образ/probe или E2B | `Makefile sandbox-up`, `sandbox-prune`, `dev_stack.py` при `SANDBOX_ENABLED=true` |
| `dev/` | `bench_dev_ui.py` | Локальный Reflex dev-UI бенчмарков: Phoenix datasets, запуск native-адаптера, визуализация и чат аналитика | `Makefile bench-dev-ui` |

`_errors.py` в корне — общий санитайзер DSN/пароля для CLI-ошибок (DSN →
`<dsn>`, пароль → `<secret>`, без raw `str(exc)`): его импортируют
`db/db_release.py`, `db/db_upgrade_smoke.py`, `db/restore_drill.py`,
`dev/e2e_runner.py`, `load/graph_load.py`, `load/listen_notify_probe.py`,
`load/phase4_load_probe.py`,
`ops/checkpoint_metrics.py`,
`ops/durability_probe.py`, `ops/phase4_triggers.py`,
`ops/production_preflight.py`, `ops/rotate_secrets_kek.py`, `ops/schema_perf.py`, `ops/storage_init.py`; `ops/storage_probe.py`
и `ops/product_memory_sync.py` используют `safe_message` из `ops/storage_init.py`.

`_bootstrap.py` в корне проверяет `pyproject.toml` и отдаёт `REPO_ROOT`; каждый
скрипт добавляет корень в `sys.path` до импорта `scripts.*`/`src.*`, чтобы
прямой запуск работал без `pytest`-`pythonpath`. `_stats.py` держит общий
nearest-rank `percentile`, `latency_summary_ms` и словарь
`CHECKPOINT_TABLE_COLUMNS` для load/ops-замеров. `quality/_common.py` держит
общие для quality-скриптов `COMMON_EXCLUDED_DIRS`, `Finding`,
`EXCLUDED_PREFIXES`, `LOG_METHODS`/`LOG_OWNERS`, `is_excluded_project` и
`LAYER_MATRIX` (parity-тест сверяет матрицу с контрактной матрицей clean
architecture).

`quality/project_structure.py` читает только `*.py` под `--root` (по умолчанию
`src/`) и не импортирует код проекта. Отчёт по умолчанию идёт в stdout:
`uv run python scripts/quality/project_structure.py --format md`,
`--format json|mermaid`, `--out <файл>` пишет только в указанный путь.
Матрица слоёв задана префиксами модулей и совпадает с контрактной; рёбра
классифицируются как `module`/`func`/`tc`, SCC получает вердикт
`import-time` или `разорван`, а строковые ссылки и `getattr` выводятся
отдельно. `--fail-on violations` возвращает exit 2 при нарушениях матрицы или
import-time цикле, `--fail-on none` (по умолчанию) только печатает отчёт.
В шапку md попадает короткий SHA HEAD; вне git — `unknown`.

`quality/coverage_floors.py coverage.json` читает машинный отчёт coverage.py
(`--cov-report=json`) и проверяет нижнюю границу 75% для `src/application/runs`,
`src/application/approvals`, `src/domain`, `src/infrastructure/http`,
`src/infrastructure/masking` и `src/ui_reflex/projection`; глобальный порог
`--cov-fail-under=75` не спасает отдельный пакет, провалившийся за счёт
остальных. Exit 0 — все пороги выполнены, exit 1 — нарушение или пакет
отсутствует в отчёте, exit 2 — файл не читается, битый JSON или нет раздела
`files`. `make coverage` и `make coverage-db` генерируют `coverage.json` и
вызывают скрипт сразу после pytest; CI-шаг `coverage` вызывает его отдельным
шагом, `coverage-db` job — через `make coverage-db`.

`devtools.audit mutation` (`make audit-mutation`) принимает порог runtime-only
mutation score через `--min-score`/`--fail-under` (алиасы) или
`SISYPHUS_MUTATION_MIN_SCORE`; без порога baseline только печатает score и
завершается успешно, ниже порога — exit 1.

`quality/domain_trace.py --check` — тонкая обёртка над
`devtools.sync.domain_trace`: сканирует tracked-дерево или добавленные строки
diff на предметную лексику, исключённые пути и мёртвые ключи `[components]`
`config/ui.toml`; провенанс ADR-0001, `CHANGELOG.md` и сам конфиг правил
разрешены `scan.allowed_provenance`. Устройство и команды синка —
`docs/arch/devtools_sync.md`.

## Контракты

- **Запуск.** Python-скрипты запускаются и как `python scripts/<группа>/<имя>.py`,
  и как `uv run python -m scripts.<группа>.<имя>`: `scripts` — регулярный пакет
  (`__init__.py` на каждом уровне), поэтому `-m` не зависит от `cwd`.
- **Корень репозитория** в Python-скриптах приходит из `scripts._bootstrap`
  (проверка `pyproject.toml` централизована), в `.sh` вычисляется через
  `$(dirname "$0")/../..`: неверная глубина иначе даёт сканеру пустую папку и
  зелёный отчёт.
- **Гейты.** `ruff check .` покрывает подпапки (`db/` в `extend-exclude`
  записан со слэшем — иначе линт молча выпал бы), `ty` проверяет `scripts`
  наравне с `src`/`tests` (полный охват — `ty check src tests scripts devtools/audit devtools/sync`).
- **Путь в `Makefile`, CI, `compose*.yml`, `Dockerfile` и документации** меняется
  тем же изменением, что и перенос файла: оператор не должен искать новое имя.
