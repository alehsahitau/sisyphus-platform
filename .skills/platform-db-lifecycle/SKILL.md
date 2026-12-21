---
name: platform-db-lifecycle
description: >-
  SQL-миграции, release, maintenance, retention и backup/restore PostgreSQL
  в Sisyphus Platform. Используй при изменении schema lifecycle или
  эксплуатационных процедур. Не трактуй загрузку skill как разрешение менять
  production или удалять данные.
metadata:
  version: "1.3.0"
  profile: "project-backend"
---

# Database lifecycle

## Preflight

1. Прочитай `db/AGENTS.md`, фактический migration runner и release targets.
2. Установи окружение, целевую БД, роль и допустимый уровень изменений.
3. Не печатай DSN, пароли и содержимое пользовательских таблиц.
4. Найди последний применённый migration path и его ledger state.
5. Раздели bootstrap, versioned migrations и повторяемый maintenance.

## Подготовь миграцию

- Не редактируй уже применённый файл: создай следующую миграцию.
- Новый путь должен идти после последнего применённого в глобальном
  порядке runner, а не только внутри выбранного домена.
- Опиши совместимость со старым и новым кодом на время release.
- Оцени locks, длительность, backfill, nullable transition и размер данных.
- Разделяй schema change и длительную обработку данных, когда единая
  операция создаёт неприемлемую блокировку.
- Не полагайся на startup приложения для production DDL.

Для новой таблицы пользовательских данных проверь catalog, ownership,
PII, retention и полный путь удаления. Обнови связанные contract-тесты.

## Проверь upgrade

Нужны разные проверки:

1. Применение к новой изолированной БД.
2. Upgrade существующей схемы с живым ledger.
3. Повторный запуск и обнаружение изменённого применённого файла.
4. Доступ runtime role и запрет её DDL.
5. Совместимость application и LangGraph schemas.

Зелёный fresh install не заменяет upgrade-test.

## Project anchors

- `scripts/db/db_upgrade_smoke.py` — smoke «схема N-1 + данные → последняя
  миграция» с проверкой ledger.
- `scripts/db/db_catalog.py --check` — сверка `db/catalog.toml` с фактическими
  таблицами, PII и retention.
- `make.exe db-verify` и `tests/unit/infrastructure/test_db_inventory.py` —
  раскладка и офлайн-инвентарь.
- Ledger SHA нормализует CRLF (`tr -d '\r'`): изменение EOL не меняет hash,
  изменение содержимого применённого файла — останавливает runner.
- Глобальный порядок проверяй по фактическому runner, а не по номеру домена.

## Release и восстановление

До выполнения state-changing команды покажи target, последствия,
предпосылки и recovery plan; получи необходимое разрешение.

- Используй штатный release path и его lock.
- Не смешивай migrator и runtime credentials.
- Проверяй backup artifact и checksum без раскрытия данных.
- Restore drill выполняй в отдельную явно выбранную БД.
- Не запускай reset, `--clean` restore, удаление volumes или массовую
  retention-очистку как обычную проверку.
- Не обещай rollback SQL, если восстановление реально требует backup
  или forward-fix.

Для PostgreSQL-правил схемы, индексов и блокировок используй reference
`platform-postgres-runtime/references/postgres.md`; миграционный lifecycle
остаётся проектным.

## Результат

Предоставь migration diff, upgrade evidence, operational risks,
роль/окружение без секретов и проверенный либо непроверенный recovery path.
