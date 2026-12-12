# `scripts/` — CLI-инструменты репозитория

Папка операторских команд: то, что запускается до появления приложения
(миграции, restore), вне его (гейты, замеры) или поверх внешних CLI
(`sh`, `psql`, `pg_dump`). Продуктовый код живёт в `src/`, здесь — обвязка.

**Правило:** новый скрипт кладётся в группу, а не в корень `scripts/`. В корне
остаются только `__init__.py` и общий санитайзер `_errors.py`. Группа отвечает
на вопрос «кто владелец и какой контур», а не «на чём написано»: `.sh` и `.sql`
живут рядом с `.py` той же группы.

## Группы

| Группа | Скрипт | Назначение | Кто вызывает |
|---|---|---|---|
| `db/` | `db_manager.sh` | Применение SQL-ledger: bootstrap → migrations → maintenance, `verify-sql`, `cleanup`, `status` | `Makefile` (`DB_MGR`: 8 целей), `db_release.py`, `dev_stack.py` |
| `db/` | `db_release.py` | Сериализованный release: advisory lock `(72401, 30)`, ledger, LangGraph setup, гранты runtime | `Makefile db-release`, CI (`db-gate`, `restore-drill`, `browser-acceptance`), `Dockerfile` (образ `migrate`), `restore_drill.py` |
| `db/` | `db_catalog.py` | Сверка `db/catalog.toml` ↔ SQL ↔ документы | `tests/contract/test_db_catalog.py`, `--check` вручную |
| `db/` | `db_upgrade_smoke.py` | Smoke «схема N-1 + данные → последняя миграция», проверка ledger | CI (job `schema`, `restore-drill`) |
| `db/` | `db_backup.sh` | `pg_dump` custom-format + `sha256` | `Makefile db-backup`, `restore_drill.py` |
| `db/` | `db_backup_prune.sh` | Retention копий по `SISYPHUS_BACKUP_RETENTION_DAYS` | `Makefile db-backup-prune`, `db_backup.sh` |
| `db/` | `db_restore.sh` | `pg_restore` + обязательный replay удалений | `Makefile db-restore`, `restore_drill.py` |
| `db/` | `replay_deletions.py` | Повтор удалений из внешнего `deletions.jsonl` после restore/PITR | `db_restore.sh`, `restore_drill.py` |
| `db/` | `restore_drill.py` | Drill: seed A/B → backup → restore → replay → release → проверки | `Makefile db-restore-drill`, CI (`restore-drill`) |
| `ops/` | `secrets.py` | Шифрование секретов env-файлов (`enc:`): статус, encrypt, decrypt; значения не печатаются | оператор, CI (`status`) |
| `ops/` | `checkpoint_metrics.py` | Read-only замер checkpoint LangGraph: строки, байты, p50/p95 | `Makefile db-checkpoint-metrics` |
| `ops/` | `model_capabilities.py` | Read-only скаутинг reasoning: `/models`, `/api/show`, `model.profile`, ручные `[capabilities.*]` | `Makefile model-capabilities` |
| `ops/check_test_dsn.py` | проверка `SISYPHUS_TEST_DATABASE_URL` перед DB-gate | `make check-db` |
| `ops/` | `durability_probe.py` | Read-only durability: репликация, архив, бэкап, сессии, autovacuum | `Makefile db-health`, `production_preflight.py` |
| `ops/` | `phase4_triggers.py` | Триггеры фазы 4 (ADR-DB-001) и приём внешних метрик | `Makefile phase4-triggers`, `phase4_load_probe.py` |
| `ops/` | `production_preflight.py` | Preflight HA/PITR: env + `pg_settings` + durability, `ready`/`blocked` | runbook `docs/arch/deployment.md` (make-цели нет) |
| `ops/` | `storage_init.py` | Идемпотентно создать бакет и lifecycle (TTL) S3-хранилища; `--check` без записи | `compose.prod-like.yml` (one-shot `storage-init`), оператор |
| `ops/` | `storage_probe.py` | Put/get/delete не-PII пробника: доступность и права S3 | оператор, приёмка стенда |
| `load/` | `graph_load.py` | Нагрузка реального графа с fake-LLM, замер checkpoint | runbook `docs/arch/deployment.md` |
| `load/` | `phase4_load_probe.py` | Probe polling QPS и ожидания пула | runbook `docs/arch/deployment.md` |
| `load/` | `load_executor.py` | Fake-executor load-стенда: lease/claim/finalize остаются продуктовыми | `compose.loadtest.yml` |
| `load/` | `load_stand.py` | Генератор очереди и метрики queue wait/throughput | `compose.loadtest.yml` |
| `quality/` | `semantic_noise.py` | N1/N2/N4/N9: ссылки, блоки комментариев, логи, маркеры | `Makefile check`, CI (`gate`), `pre_commit.sh` |
| `quality/` | `observability_lint.py` | L1 `FATAL` вне allow-list, L2 `except` без лога | `Makefile check`, CI (`gate`), `pre_commit.sh` |
| `quality/` | `ruff_policy.py` | Политика подавлений `PLC0415`/`S608` (AST + `tokenize`) | `Makefile policy-check` (внутри `check`), CI (`gate`), `tests/unit/test_ruff_policy.py` |
| `quality/` | `project_structure.py` | Read-only карта `src/`: пакеты и LOC, граф импортов, метрики Martin, циклы, нарушения слоёв, недостижимые модули | агент или оператор вручную |
| `quality/` | `pre_commit.sh` | Быстрый гейт; `--staged` — режим git-хука | `Makefile check-fast`, git-хук `pre-commit` |
| `quality/` | `install_hooks.py` | Установка и проверка git-хука | `Makefile hooks-install`, `hooks-check` |
| `dev/` | `dev_stack.py` | Локальный стек: postgres → phoenix → worker → UI с остановкой дерева | `Makefile up`, `--check` по документации |

`_errors.py` в корне — общий санитайзер DSN/пароля для CLI-ошибок: его
импортируют `graph_load`, `phase4_load_probe`, `phase4_triggers`,
`production_preflight`, `restore_drill`, `storage_init`, `storage_probe`.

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

## Контракты

- **Запуск.** Python-скрипты запускаются и как `python scripts/<группа>/<имя>.py`,
  и как `uv run python -m scripts.<группа>.<имя>`: `scripts` — регулярный пакет
  (`__init__.py` на каждом уровне), поэтому `-m` не зависит от `cwd`.
- **Корень репозитория** вычисляется от глубины пакета (`parents[2]` в Python,
  `$(dirname "$0")/../..` в `.sh`) и проверяется по наличию `pyproject.toml`:
  неверная глубина иначе даёт сканеру пустую папку и зелёный отчёт.
- **Гейты.** `ruff check .` покрывает подпапки (`db/` в `extend-exclude`
  записан со слэшем — иначе линт молча выпал бы), `mypy` проверяет `scripts`
  наравне с `src`/`tests`.
- **Путь в `Makefile`, CI, `compose*.yml`, `Dockerfile` и документации** меняется
  тем же изменением, что и перенос файла: оператор не должен искать новое имя.
