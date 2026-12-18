# devtools/audit — единый контур аудита проекта

Пакет `devtools/audit` — единственное место для проверок зависимостей, SBOM,
производительности и мутаций; отчёты пишутся в `logs/devtools/audit/`, а не в
корень репозитория.

## Границы

- Не входит в продуктовый образ и не импортируется из `src/`.
- Новых видов аудита не вводит: только существующие проверки проекта.
- Артефакты — `logs/devtools/audit/` (в `.gitignore`), очищаются одной командой.
- Сетевые проверки без сети падают (`fail`), а не «пропускаются успешно».
- `perf` создаёт и удаляет строки в `app.*`, поэтому DSN обязан указывать на
  локальную БД; явное переопределение — `SISYPHUS_PERF_ALLOW_REMOTE_DB=1`.
  Namespace прогона включает PID и случайный суффикс, поэтому параллельные
  сессии не удаляют строки друг друга.
- `devtools/agent` — отдельный проект со своими `uv.lock`/`bun.lock`; аудит
  зависимостей обязан покрывать и его, иначе контур даёт ложное чувство
  полноты.

## Состав

| Модуль | Проверка | Внешние требования |
|---|---|---|
| `cli.py` | оркестрация, summary, exit-код | — |
| `paths.py` | единые пути артефактов | — |
| `safety.py` | локальный DSN и уникальный namespace perf-прогона | — |
| `osv.py` | OSV по lock-файлам приложения и `devtools/agent` (Python и npm) | сеть |
| `perf.py` | медиана/IQR критических путей без LLM; только локальная БД | PostgreSQL для `pg-*` |
| `perf_db_trace.py` | диагностика транзакций/fsync worker-пути | PostgreSQL |
| `mutation.py` | scoped cosmic-ray во временной копии; таймаут на baseline/init/exec; порог runtime-only score | — |

`pip-audit` и `uv export` вызываются из `cli.py` как подпроцессы: экспорт и
аудит идут против lock-файлов соответствующих проектов (корень и
`devtools/agent`), а не против установленного окружения.

## Контракт артефактов

- `summary.md` — человекочитаемый итог с таблицей и ссылками на логи;
- `summary.json` — то же для скриптов и CI;
- `sbom.json`, `osv-report.json`, `perf-report.json`, `requirements-*.txt`,
  `requirements-devtools-*.txt` — машинные отчёты конкретных проверок;
- `<name>.log` — полный stdout/stderr каждой проверки.

Перед запуском выбранной проверки её машинный отчёт удаляется: упавшая проверка
не должна оставлять артефакт, который выглядит как свежий результат.

Пути нельзя менять точечно в скриптах: единственный источник — `paths.py`.

## Make-обёртки

`audit` (deps + deps-all + osv + sbom), `audit-deps`, `audit-deps-all`,
`audit-osv`, `audit-sbom`, `audit-perf`, `audit-mutation`, `audit-list`,
`audit-clean`. Прежние имена `perf`, `mutation`, `sbom`, `audit-all` оставлены
алиасами; `sbom` — алиас `audit-sbom`, артефакт пишется только в
`logs/devtools/audit`, корневой `sbom.json` больше не создаётся.

Мутационный baseline запускается `make audit-mutation` или
`uv run python -m devtools.audit mutation`. По умолчанию мутируется
`src/application/runs/policy.py` с фиксированным набором тестов; `--module`,
`--tests` и `--timeout` меняют scope и таймаут. Порог задаётся
`--min-score` (алиас `--fail-under`) или переменной
`SISYPHUS_MUTATION_MIN_SCORE`, в процентах `0..100`: сравнивается
runtime-only score (синтаксический шум BitOr исключается), при значении ниже
порога процесс возвращает exit 1; без порога score только печатается. Порог
вне диапазона или не число — ошибка конфигурации CLI.

## Coverage floors

`scripts/quality/coverage_floors.py` проверяет нижние границы покрытия 75% по
`coverage.json` для критических пакетов `src/application/runs`,
`src/application/approvals`, `src/domain`, `src/infrastructure/http`,
`src/infrastructure/masking`, `src/ui_reflex/projection`. Запуск —
`uv run python scripts/quality/coverage_floors.py coverage.json` после прогона
coverage с `--cov-report=json`. Скрипт встроен в `make coverage` (входит в
`make check`) и `make coverage-db`: обе цели генерируют `coverage.json` и
вызывают проверку сразу после pytest; CI-шаг `coverage` запускает скрипт
отдельным шагом, а job `coverage-db` получает его через `make coverage-db`.
Exit 0 — все пороги выполнены, exit 1 — нарушение или пакет отсутствует в
отчёте, exit 2 — файл не читается, некорректный JSON или нет раздела `files`.

## CI

`.github/workflows/audit.yml` запускает `make audit` по расписанию и вручную,
загружает `logs/devtools/audit` артефактом. Аудит не входит в `make check`:
он требует сети, а гейт должен работать офлайн.

## Что остаётся вне контура

- Сканирование контейнерных образов (`trivy`/Docker Scout) — отдельный шаг
  обновления базовых образов.
- Секрет-скан кода и bundle, OSV/OWASP ZAP по живому приложению.
- Диагностика запусков и браузерных сессий — `devtools/agent`.
