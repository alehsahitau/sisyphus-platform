# src/agent_core/persistence — checkpointer, store и fail-closed bootstrap

Пакет управляет **исполняемым** состоянием LangGraph. Прикладные таблицы
(`app.runs`, `app.conversations`, ...) — отдельный слой
infrastructure; смешивать их нельзя.

```text
persistence/
├── schema.py        # LANGGRAPH_SCHEMA, PUBLIC_SCHEMA, search_path и cleanup-схемы
├── settings.py      # PersistenceConfig (env_prefix='PERSISTENCE_'), DSN и пул
├── checkpointer.py  # PersistenceHandle, create_*/init_*_persistence
└── __init__.py
```

## Два независимых слоя

1. **Прикладной** (`app.*`): durable запуски, журнал событий, история чата,
   подтверждённые данные, proposals/decisions.
2. **LangGraph** (схема `langgraph`): `checkpoints`, `checkpoint_blobs`,
   `checkpoint_writes`, `store` — состояние графа по super-step. Только эта
   схема: копии тех же таблиц в `public` запрещены.

`db/bootstrap` создаёт только схему LangGraph; `app.*` создаются
миграциями. Legacy-таблицы (`thread_lifecycle`, `app.events`) рантаймом не
используются. Bootstrap исторически создавал пустые копии и в `public`; их
удаляют `183_public_schema/010_drop_public_langgraph_copies.sql` и
`maintenance/040_drop_public_langgraph_copies.sql`, а новая миграция
`274_langgraph_indexes/010_checkpoint_thread_indexes.sql` добавляет
framework-индексы LangGraph 3.3.0 по `thread_id`, которых нет в bootstrap
(он помечает версии 0..9).

## Схема и `search_path`

- Каноническая и только рабочая схема LangGraph — `langgraph`; имя задаёт
  константа `LANGGRAPH_SCHEMA` (`schema.py`), переключателя схемы в env/конфиге
  нет. `public` допускается только как хвост `search_path` для расширений и как
  legacy-копии под очистку.
- Bootstrap исторически создавал копии в `public`; миграция
  `183_public_schema/010_drop_public_langgraph_copies.sql` удаляет пустые копии
  (и таблицы версий) и останавливается, если в копии есть строки.
  `db/maintenance/040_drop_public_langgraph_copies.sql` повторяет ту же очистку
  после restore drill. Очистка аккаунта, разговоров и retention чистит и
  `langgraph`, и legacy `public` через общий `LANGGRAPH_CLEANUP_SCHEMAS`.
- Runtime-роль фиксирует путь явно:
  `ALTER ROLE <runtime> IN DATABASE <db> SET search_path = langgraph, public;`.
  `public` в конце нужен расширениям и общим типам, но не таблицам LangGraph.
  Глобальный вариант — `ALTER ROLE <runtime> SET ...`; настройка роли действует
  на все соединения, включая пул приложения.
- `psycopg_conninfo()` всегда добавляет `-c search_path=langgraph,public`. Если в
  DSN уже есть `options` с `search_path`, конфиг не подменяет его молча: пишет
  WARNING и оставляет DSN как есть; оператор обязан привести DSN и роль к
  контракту `langgraph, public`.
- Startup fail-closed: при открытии пула (`init_persistence_with_fallback`,
  до bind MCP/provisioning) проверяются `to_regclass('public.checkpoints')` и
  `to_regclass('public.store')`. Если копия существует, пишется ERROR и
  поднимается `RuntimeError` с инструкцией запустить maintenance; пул
  закрывается. In-memory тестовый handle создаётся только явным helper'ом и
  проверку не затрагивает.

## Публичный API

| Символ | Назначение |
|---|---|
| `LANGGRAPH_SCHEMA` / `LANGGRAPH_CLEANUP_SCHEMAS` | Каноническая схема `langgraph` и список очистки (`langgraph`, legacy `public`) |
| `PersistenceBackend` | `POSTGRES` / `IN_MEMORY` |
| `PersistenceHandle` | `checkpointer`, `store`, `backend`, `is_postgres`, `fallback_reason` (только in-memory helper), `aclose()` |
| `create_postgres_persistence()` | Низкоуровневый контекстный менеджер: пул + `AsyncPostgresSaver` + `AsyncPostgresStore` |
| `create_persistence_with_fallback()` | Контекстный вариант без fallback: недоступная БД → `PersistenceUnavailableError` |
| `init_persistence_with_fallback()` | Долгоживущий вариант: пул закрывается через `handle.aclose()`, fallback нет |
| `create_in_memory_persistence(reason=...)` | Явный тестовый helper: `InMemorySaver()` + `InMemoryStore()`; bootstrap его не вызывает |

Правила:

1. **Причина недоступности конкретна**: `missing_dsn: <error>`,
   `non_postgres_dsn_scheme:<scheme>`,
   `postgres_unavailable:<ErrorType>: <error>`. Она попадает в `FATAL`-лог и в
   `PersistenceUnavailableError`; in-memory fallback удалён.
2. **Пул закрывается всегда**, в том числе если `AsyncConnectionPool.open()` не
   удался (иначе процесс течёт пулами при каждом ретрае).
3. `PersistenceHandle` не содержит фонового обслуживания БД: retention — это
   SQL-функции `maintenance.purge_*` и `pg_cron`.
4. Смена персистентности сбрасывает кэш графов через
   `AgentRegistry.bind_persistence()`.

## Конфигурация

`PersistenceConfig` читает `PERSISTENCE_*`, `config/persistence.prod.toml` в
профиле `prod` и дефолты класса (подхватывает `DATABASE_URL`, если
`PERSISTENCE_DSN` не задан) через `resolve_env_value` (process env → dotenv →
расшифровка `enc:`), нормализует
`postgresql+asyncpg://` / `postgresql+psycopg://` в conninfo `psycopg` и
выставляет `search_path=langgraph,public`. Имя схемы не настраивается: отдельного
поля и env-ключа нет. Если в DSN уже есть `options` с `search_path`,
он имеет приоритет: конфиг не подменяет его, а пишет предупреждение о расхождении.
Пул: `min_size`, `max_size`, `timeout`, `max_idle`, `max_lifetime`,
`prepared_statements`. Последний флаг отключает `prepare_threshold` (значение
`None`) для PgBouncer, который не разделяет prepared statements между клиентами;
по умолчанию включён (`prepare_threshold=0`).

В production `config/persistence.prod.toml` задаёт `auto_setup=false`: схему
меняет `make db-release` вне UI/worker, а недоступная БД останавливает
startup/readiness (`PersistenceUnavailableError`). In-memory fallback в
конфигурации и bootstrap отсутствует; `create_in_memory_persistence()` — только
явный тестовый helper.

Два дефекта, найденных на живом PostgreSQL 16.14 и закрытых тестами:

- **`psycopg` async на Windows требует `SelectorEventLoop`.** С
  `ProactorEventLoop` пул не поднимается, и fail-closed bootstrap останавливает
  старт вместо тихого перехода в память. Точки входа вызывают `run_compatible()`
  (`src/infrastructure/runtime.py`): `asyncio.Runner` с `SelectorEventLoop` на Windows.
- **`options` в conninfo кодируется только `%20`.** `urlencode` по умолчанию
  даёт `+`, а libpq не декодирует его как пробел → `unrecognized configuration
  parameter "+search_path"`. Используется `quote_via=quote`.

## Непереговорные инварианты

- LangGraph-таблицы живут только в `langgraph`; копии в `public` запрещены.
  Старт падает, если копия обнаружена, поэтому схему нельзя «починить» сменой
  `search_path` в DSN без переноса данных.
- Запрещён несогласованный `DELETE FROM checkpoints`: таблицы связаны цепочками
  `DeltaChannel` и пространствами `checkpoint_ns`. Очистка — атомарно по
  `thread_id` (`adelete_thread`).
- Retention: журнал завершённых запусков — 30 дней, неактивная история —
  6 месяцев, истёкшие сессии — `maintenance.purge_expired_sessions`. Файловая
  память не имеет SQL purge-функции: ревизии чистит
  `MemoryWorkspaceService.cleanup_history` (окно 20 ревизий/90 дней), строки
  control plane уходят вместе с аккаунтом, контент — из S3.
- Чекпоинты LangGraph удаляются только **целым тредом** и только если у треда
  нет активного запуска (`accepted`/`running`/`awaiting_decision`); частичное
  удаление ломает цепочку `DeltaChannel` и `checkpoint_ns`. Срок — 6 месяцев,
  как у разговора; продолжение давнего чата создаёт свежий чекпоинт и сохраняет
  тред. `store` живёт до удаления аккаунта (TTL-записи чистит сам store).
- Вокруг `interrupt()` запрещены неидемпотентные мутации: при resume LangGraph
  повторно исполняет узел с начала до точки `interrupt()`.
- Подтверждаемые пользовательские данные меняются только через approval use
  case (владелец + optimistic locking).

## Типы состояния и checkpoint-сериализация

Версии по `uv.lock` (2026-12-19): `langgraph` 1.3.5,
`langgraph-checkpoint-postgres` 3.3.0. `checkpoints.checkpoint` — JSONB:
в него попадают только примитивные значения каналов и служебные поля. Всё
остальное уходит в `checkpoint_blobs`/`checkpoint_writes` через
`JsonPlusSerializer` (msgpack).

Поддерживаются: `str/int/float/bool/None`, `bytes`, `bytearray`, `datetime`,
`date`, `time`, `timedelta`, `UUID`, `Decimal`, `set`, `frozenset`, `deque`,
`pathlib.Path`, `zoneinfo.ZoneInfo`, `re.Pattern`, IP-адреса, `Enum`, Pydantic
v1/v2, dataclass, namedtuple, LangChain messages/documents и типы LangGraph
(`Send`, `Command`, `Interrupt`, `StateSnapshot`, ...).

Два режима отказа, подтверждённые пробой на `PostgresSaver`:

- **Произвольный класс** в значении канала: `TypeError: Type is not msgpack
  serializable: <Class>`. Запись checkpoint падает, запуск не финализируется.
- **NUL (`\u0000`) в primitive string channel**: PostgreSQL отвечает
  `UntranslatableCharacter: unsupported Unicode escape sequence`, потому что
  JSONB не хранит `\u0000`. Сообщения (`messages` — list) уходят в msgpack и
  этот дефект не задевают; опасны именно отдельные строковые каналы состояния.

Правила для `AgentSpec`/middleware:

- не класть в состояние произвольные объекты и классы; только поддерживаемые
  типы или их комбинации в `dict`/`list`;
- текст пользователя держать в `messages`/`dict`/`list`, а не в primitive
  string channel;
- при добавлении канала с текстом проверять round-trip через реальный
  checkpointer, а не только через `MemorySaver`.

`create_postgres_persistence` оборачивает saver в
`_GuardedAsyncPostgresSaver`: перед `aput` primitive string channels проверяются
на NUL и C0-контролы (кроме `\n`, `\r`, `\t`). Нарушение даёт
`CheckpointStateError` с именем канала и не доходит до PostgreSQL; значения
не-строки остаются на проверку `JsonPlusSerializer`. Guard проверяет только
значения primitive string channels: имена каналов, `channel_versions` и
`metadata` контролируются LangGraph (NUL из metadata вычищается самим
`get_checkpoint_metadata`), а не этим guard'ом. Это закрывает DB-specific отказ
JSONB, но не заменяет allowlist каналов и проверку произвольных классов — они
входят в шаг шифрования checkpoints.

По умолчанию десериализация неизвестного типа разрешена с предупреждением
`Deserializing unregistered type ... This will be blocked in a future version`.
Для fail-closed можно включить `LANGGRAPH_STRICT_MSGPACK=true`, но тогда
Pydantic/dataclass/enum нужно явно добавить в allowlist; это отдельное решение,
а не «безопасный дефолт».

Аудит логов `worker.log`/`memory-worker.log` не нашёл ошибок сериализации
checkpointer: ошибки в этих файлах — обрыв соединения с PostgreSQL при остановке
сервера и `ConnectionResetError` Windows event loop. В dev-БД
`checkpoint_blobs` пуст, `checkpoint_writes` содержит только `null`/`msgpack`;
форматов `pickle`/`json` нет.

Контракт поддерживаемых типов закреплён unit-тестом
`tests/unit/infrastructure/test_checkpoint_serialization.py`. DB-level
regression-тест NUL в primitive string channel —
`tests/integration/test_checkpoint_guard.py`; он исполняется в контуре
`pytest tests/integration --require-db`, а не в обычном gate без PostgreSQL.

## Проверено на живой БД

`db/bootstrap` + все миграции `db/migrations/<домен>` + `db/maintenance` применяются без ошибок;
`init_persistence_with_fallback()` с реальным DSN даёт `backend=postgres`,
`fallback_reason=None`; `aclose()` идемпотентен. Интеграционные тесты:
`tests/integration/test_postgres_persistence.py`,
`test_durable_runs_schema.py` (пропускаются без Docker).

## Read-only замер latency планов

`scripts/ops/schema_perf.py` выполняет `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`
для репрезентативных SELECT readiness, checkpoint lookup, store lookup и
retention-скана в read-only соединении. DSN берётся только из
`SCHEMA_PERF_DATABASE_URL` или явного `--dsn` (`DATABASE_URL` не читается);
отчёт содержит `synthetic: true`, `generated_at`, planning/execution ms и
p50/p95 по `--repeats`. `--max-p95-ms` возвращает код 1 при превышении p95
execution_ms любого запроса; ошибки конфигурации/БД — 2, DSN санитизируется
через `scripts._errors.sanitize_error`.
