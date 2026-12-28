# devtools/sync — повторяющийся синк Sisyphus → sisyphus-platform

Пакет `devtools/sync` автоматизирует повторяющийся перенос изменений из
исходного репозитория Sisyphus в платформу и в SHA-256 push-зеркало. Он живёт
вне `src/`, не импортируется продуктовым кодом и не входит в продуктовый образ;
исходный Sisyphus остаётся только для чтения. CLI — `python -m devtools.sync`,
обёртки — `make sync-*`.

## Границы и источники правды

| Артефакт | Назначение |
|---|---|
| `devtools/sync/sync_rules.toml` | Единый машиночитаемый источник: исключённые пути с причинами, переименования, подсказки адаптации, кластеры владения `F`/`D`/`A`/`U`/`T`/`X` + `R` по умолчанию, модели worker/reviewer/приёмки, запрещённый лексикон и разрешённый провенанс |
| `devtools/sync/sync_state.toml` | SHA последнего синхронизированного среза: общая база, локальный и remote ref источника, previous/synced коммиты платформы и зеркала |
| `devtools/sync/templates/` | Шаблоны брифов `worker-common.md`, `reviewer-common.md`, `cluster.md`, `index.md` |
| `scripts/quality/domain_trace.py` | Тонкая quality-обёртка над `devtools.sync.domain_trace` для `make check` и CI |
| `tests/unit/devtools/test_sync_*.py` | Unit/contract-тесты правил, состояния, планирования, зеркала и сканеров |

`sync_rules.toml` — единственное место, где перечислены запрещённые
предметные термины и шаблоны удалённых путей; `scan.allowed_provenance`
разрешает их только в `docs/adr/0001-engine-extraction.md`, `CHANGELOG.md` и
самом конфиге правил. Остальные новые файлы, включая тесты и документацию,
не должны содержать эти термины.

## Состояние и семантика SHA

- `source_common_base_commit` — общий предок локальной и remote-ветки
  источника на момент синка.
- `source_local_commit` и `source_remote_commit` — отсечки локального и
  remote-потока источника; remote-only коммиты учитываются отдельно и не
  теряются.
- `platform_previous_commit` — база последнего синка для `verify` и diff.
- `platform_synced_commit` — база для следующего запуска `mirror`.
- `platform_mirror_commit` — голова push-зеркала (SHA-1 или SHA-256).

`record` обновляет только явно переданные поля, сохраняет LF-окончания и
атомарно перезаписывает файл; state читается и валидируется при каждой
команде. После успешного `mirror` и push оркестратор записывает новые
`platform_synced_commit` и `platform_mirror_commit`.

## Команды

| Команда | Назначение |
|---|---|
| `status` | Состояние источника относительно state: ветка, HEAD, remote, CRLF-шум, pending-коммиты и блокеры; `--check` возвращает 1 при отставаниях/грязном дереве |
| `plan` | План переноса: новые/изменённые/удаляемые/исключённые файлы, кластеры, подсказки адаптации, шум CRLF, блокеры; `--json`, `--out`, `--briefs-dir` |
| `snapshot` | Read-only снимки refs через `git archive`, бинарно-безопасные diff и `manifest.json`; каталог обязан быть вне репозитория и непустым запрещён |
| `briefs` | Генерация `worker-common.md`, `reviewer-common.md`, `cluster-<KEY>.md`, `index.md` с моделями, состоянием и ownership-шаблонами |
| `verify` | Проверка чистоты дерева, `git diff --check`, предметной лексики/исключённых путей в diff, типовых секретов и CRLF в добавленных строках, маппинг затронутых гейтов; `--json`/`--out`; exit 1 при ошибках |
| `late-commits` | Новые коммиты в `[source].branch` и `watch_branches` относительно `source_local_commit` (`git cherry` отсекает уже перенесённые patch-эквиваленты); `--ref`, `--json`, `--out`, `--check` (exit 1 при находках) |
| `record` | Запись `sync_state.toml` после зелёных гейтов и push |
| `mirror` | Предпуш-скан секретов/CRLF/whitespace, перенос коммитов платформы в push-зеркало снимками деревьев, сверка fingerprint и fast-forward push; неудачный push откатывает зеркало к remote, устаревшее «впереди remote» зеркало выравнивается автоматически; `--dry-run`, `--no-push`, `--no-remote`, `--allow-dirty` |
| `domain-trace` | Скан предметной лексики, исключённых путей и мёртвых ключей `[components]` в tracked-дереве или в добавленных строках diff; `--check`, `--base`, `--rev`, `--json` |
| `db-check` | Сверка SQL снимка или git-ref источника с каталогом, таблицами, views, индексами, maintenance-функциями и retention-зонами платформы; пути, исключённые `sync_rules.toml`, пропускаются; `--check`, `--json` |
| `gates` | План затронутых проверок по изменённым путям; `--paths`, `--base`, `--json`, `--run`, `--run-requires`, `--include-final` |

Все команды принимают `--rules` и `--state`; путь к source/mirror при
необходимости переопределяется флагами. Команды с `--out` пишут UTF-8/LF и
удобны для машинного разбора в оркестраторе.

## Зеркало: протокол без частичного push

`mirror` работает по протоколу снимков деревьев:

1. Проверяет чистоту платформы (CRLF-only шум допускается с заметкой) и
   зеркала; `--dry-run` не меняет зеркало и remote.
2. Сверяет дерево базы платформы (`state.platform_synced_commit`) с деревом
   головы зеркала по каноническому SHA-256 fingerprint. Fingerprint строится
   по сырым git-blob'ам (`ls-tree` + `cat-file --batch`) и не зависит от
   `core.autocrlf`, настроек рабочего дерева и алгоритма SHA-1/SHA-256.
3. Для каждого коммита `base..platform_head` полностью заменяет рабочее дерево
   зеркала архивом коммита (с отключённой EOL-конвертацией), выставляет
   executable-биты из дерева-источника, создаёт коммит с метаданными
   источника (автор, дата, сообщение; коммиттер — из `[mirror]`) и сохраняет
   бинарные файлы байт-в-байт.
4. После переноса повторно сверяет fingerprint дерева платформы и зеркала.
5. Перед push повторно читает remote SHA; если remote изменился после начала
   операции, push отменяется. Push идёт только fast-forward, после него remote
   SHA ещё раз сверяется с локальной головой зеркала.

`mirror` поддерживает SHA-256 репозитории-зеркала (`platform_mirror_commit`
длиной 64 hex) и не использует shell. До записи зеркала он проверяет
добавленные строки `base..platform_head` на типовые секреты (`xoxb-`, `ghp_`,
`sk-`, `AKIA`, `glpat-` и др.), CRLF и whitespace-ошибки `git diff --check`.
При расхождении базовых деревьев, расхождении историй зеркала и remote или
ошибке любого шага операция останавливается до push; частичной публикации
нет. Если push не прошёл, локальное зеркало откатывается к `rollback_head`
(remote), а устаревшее зеркало «впереди remote» от прошлого неудачного запуска
выравнивается к remote автоматически — повторный запуск не требует ручного
`reset --hard`.

## Quality-скан `domain_trace`

`scripts/quality/domain_trace.py --check` исполняется в `make check`, CI job
`gate` и полном режиме `scripts/quality/pre_commit.sh`:

- ищет запрещённый лексикон из `sync_rules.toml` в tracked-файлах или только в
  добавленных строках `--base..--rev`;
- разрешает провенанс `docs/adr/0001-engine-extraction.md`, `CHANGELOG.md` и
  `devtools/sync/sync_rules.toml`;
- ловит появление исключённых путей в дереве или diff;
- проверяет `[components]` в `config/ui.toml`: ключ без потребителя в
  `src/ui_reflex/**/*.py` даёт ошибку `dead-ui-config`;
- `--json` выдаёт список находок, `--check` возвращает 1 при ошибках и 0 при
  чистом результате; конфигурационные ошибки — exit 2.

## `db-check`

`db-check` собирает схему платформы из `db/catalog.toml`, `db/**/*.sql` и
`scripts/db/db_manager.sh`: таблицы, views/materialized views, индексы,
функции и retention-зоны `060_retention_lag.sql` (`'<zone>'::TEXT`). Источник
читается из готового каталога снимка (`--source-dir`) или из git-объектов
(`--ref`, по умолчанию локальный и remote SHA из state). Отчёт содержит
`source-only-table`, `source-only-index`, `source-only-function`,
`source-only-retention-zone`, статистику сущностей и список
`platform-only-zones`; ссылки на известные платформе views/индексы не
считаются отсутствующими таблицами. Пути источника, исключённые
`sync_rules.toml`, пропускаются и считаются в `stats.excluded_files`, поэтому
`--check` по сырому source-ref не краснеет на продуктовых таблицах.
`--check` возвращает 1 при находках.

## Брифы и планировщик гейтов

`briefs` пишет файлы только вне репозитория (внутри — `SyncConfigError`):
общие правила worker'а и ревьюера, отдельный бриф на каждый кластер и
индекс-план. В брифах фиксированы модели из `[models]`, текущее состояние
синка, ownership-шаблоны и запрет на коммиты/чужие пути.

`gates` сопоставляет пути с кластерами (`F`→`toolchain`, `D`→`db`,
`A`→`agent`, `U`→`ui`, `T`→`bench`, `X`→`docs`, `R`→`runtime`), добавляет
теги `tests`, `docs`, `src` и собирает проверки: всегда `domain_trace`,
`semantic_noise`, затем ruff/format/policy, `ty`, `module_size`, изменённые
unit/contract-тесты, контракты toolchain/devtools/БД/агента/UI/bench/runtime,
`integration` с требованием `postgres`, UI-прогоны с требованием
`postgres+browser` и финальный `full_check` (`make check`). По умолчанию
`--run` пропускает `final`-проверку и проверки с внешними требованиями; флаги
`--include-final` и `--run-requires` включают их явно.

## Playbook синка

Организационный поток вокруг инструментов зафиксирован в проектном skill
`.skills/sync-sisyphus/SKILL.md` (пакет `sync` в
`.skills/context-map/references/packages.md`). Он покрывает полный цикл:
фиксация отсечки и проверка поздних UI-коммитов → `plan` и правка
`sync_rules.toml` → ревью анализа `beam-contributor#max` до `accept` →
`snapshot` и ownership-карта на все non-excluded пути → параллельные worker'ы
`deepseek-v4.1-flash#max` с непересекающимися зонами и per-slice ревью
`beam-contributor#max` → интеграция и полные гейты (unit/contract, свежая
test DB и `--require-db`, `reflex compile`/E2E/visual baselines, audit,
`domain_trace`, `db-check`, `module_size`) → финальная приёмка
`hy4-flash#high` → логические коммиты, `mirror`, CI 10/10, `record` полных
SHA и state-коммит → очистка временных артефактов и тестовых БД.

Правила ownership и ревью-гейтов не заменяют `AGENTS.md` и контракт-тесты:
skill — процедура, а не расширение полномочий; актуальные исключения,
лексикон, адаптации и модели живут в `sync_rules.toml`.

## Make-цели и окружение

`make sync-status|plan|snapshot|briefs|verify|late-commits|record|mirror|db-check|gates`
вызывают соответствующие команды; `SYNC_OUT` и `SYNC_BRIEFS` задают каталоги
снимков и брифов вне репозитория (по умолчанию соседние каталоги
`../sisyphus-sync-snapshots` и `../sisyphus-sync-briefs`), `ARGS` передаёт
дополнительные флаги. `make sync-domain-trace` запускает quality-обёртку.
На Windows `uv`/`make` берутся с суффиксом `.exe`; локальные git-операции
совместимы с WSL, сетевой `git` выбирается через `git.exe`
(`SISYPHUS_GIT_EXE` переопределяет бинарник).

Типы и линт: `devtools/sync` входит в общий охват
`ty check src tests scripts devtools/audit devtools/sync` и `ruff check .`;
изоляция от `src/` закреплена контракт-тестом
`tests/contract/test_devtools_isolation.py`.
