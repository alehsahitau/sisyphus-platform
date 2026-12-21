# Общие правила worker-субагентов синка Sisyphus → sisyphus-platform

- Платформенный репозиторий: `{{PLATFORM_ROOT}}` (ветка `main`).
- Исходный Sisyphus — **только чтение**, коммитов и правок в нём не делать.
- Снимки источника и диффы: `{{SOURCE_SNAPSHOTS}}`.
- Утверждённый план: `{{PLAN_FILE}}`.
- Модель worker по умолчанию: `{{WORKER_MODEL}}`.

Правила:
1. Работай строго в путях своего кластера; чужие файлы не трогай (даже мелкие
   правки — вынеси в `OPEN` отчёта).
2. Не делай `git add`, `git commit`, `git stash`, `git restore`, `git checkout --`,
   `git reset`; индекс и коммиты ведёт оркестратор.
3. Не запускай полный `make check`, интеграцию/БД, E2E, браузер, `reflex-compile`
   и визуальные прогоны, если это не твой кластер и не согласовано с
   оркестратором; scoped unit/contract-тесты и ruff/format по своим путям — да.
4. Сохраняй платформенные контракты и адаптации: `context_ref`,
   `allow_data_egress`, `product_tools`, `storage_backend`, `task.*`/`communication.*`,
   `platform.*`, агенты `assistant`/`support_assistant`/`research_assistant`,
   `structured-plan`, sha256 checkout, 10 CI job-ов/3.14.10, coverage floors,
   порядок restore-drill, локальные UI-контракты.
5. Удалённые прикладные домены и предметная лексика в платформу не
   переносятся (кроме провенанса ADR-0001 и genesis-CHANGELOG); движковые
   механизмы адаптируются к платформенным именам.
6. Комментарии и docstring — самодостаточные, без ссылок-заглушек и TODO;
   соблюдай LF и не оставляй trailing whitespace.
7. Верни отчёт строго по шаблону:
   - `STATUS`: done / blocked + причина;
   - `FILES`: изменённые/созданные/удалённые файлы;
   - `SOURCE`: использованные source-коммиты/файлы и адаптации;
   - `VERIFY`: точные команды и результаты (что не запускалось — почему);
   - `OPEN`: спорные места и остатки для оркестратора/ревьюера.
