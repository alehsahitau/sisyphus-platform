# config/ — файлы конфигурации и инварианты

Все настраиваемые параметры инфраструктуры и агентного ядра вынесены из `.py`-кода в типизированные классы на базе `BaseAppConfig` (`src/infrastructure/config/app_config.py`). Каждый слой имеет свой класс, а файл `config/<name>.toml` существует, только если он **меняет поведение**: значение отличается от дефолта класса, файл несёт данные поставки (тексты, тема UI, каталоги i18n) или задаёт профильную политику оверлея. Файл, все ключи которого повторяют дефолты, удаляется: ключ в TOML сильнее модели, поэтому дубль «замораживает» значение и молча отменяет будущую правку кода. Профильный оверлей подхватывается автоматически (`config/<name>.prod.toml` перекрывает `config/<name>.toml` при `APP_ENV=prod`), если файл существует.

| Класс настроек | Модуль | Файл в каталоге | Префикс env |
|---|---|---|---|
| `HttpConfig` | `src/infrastructure/http/settings.py` | — | `HTTP_` |
| `LoggingConfig` | `src/infrastructure/logging/settings.py` | нет — дефолты класса | `LOG_` |
| `MaskingConfig` | `src/infrastructure/masking/settings.py` | нет — дефолты и правила `masking/rules.py` | `MASK_` |
| `PhoenixTracingConfig` | `src/agent_core/agent_tracing/settings.py` | `config/tracing.toml` + `tracing.prod.toml` | `PHOENIX_` |
| `AgentRuntimeConfig` | `src/agent_core/agents/settings.py` | `config/agents.toml` | `AGENT_` |
| `HarnessConfig` | `src/agent_core/harness/settings.py` | `config/harness.toml` | `HARNESS_` |
| `LLMConfig` | `src/agent_core/models/settings.py` | `config/llm.toml` (`[pricing]` — тарифы, `[models.*]` — аргументы генерации, `[capabilities.*]` — reasoning) | `LLM_` |
| `PersistenceConfig` | `src/agent_core/persistence/settings.py` | `config/persistence.prod.toml` (базы нет — дефолты класса) | `PERSISTENCE_` |
| `MemoryConfig` | `src/infrastructure/config/memory.py` | нет — дефолты класса | `MEMORY_` |
| `NotificationsConfig` | `src/infrastructure/config/notifications.py` | нет — дефолты класса | `NOTIFICATIONS_` |
| `ScreeningConfig` | `src/infrastructure/config/screening.py` | нет — дефолты класса (выключен) | `SCREENING_` |
| `FeatureConfig` | `src/infrastructure/config/features.py` | `config/features.toml` (поддержка включена) | `FEATURES_` |
| `MCPConfig` | `src/agent_core/mcp/settings.py` | нет — дефолты класса, примеры серверов в [src_agent_core_mcp](./src_agent_core_mcp.md) | `MCP_` |
| `SearchConfig` | `src/infrastructure/search/settings.py` | нет — дефолты класса | `SEARCH_` |
| `SpeechConfig` | `src/infrastructure/config/speech.py` | нет — дефолты класса (`small`/`int8`/CPU) | `SPEECH_` |
| `SandboxConfig` | `src/infrastructure/sandbox/settings.py` | нет — выключен по умолчанию, в `prod` запрещён | `SANDBOX_` |
| `SupportConfig` | `src/infrastructure/config/support.py` | `config/support.toml` (GitHub-обращения включены) | `SUPPORT_` |
| `StorageConfig` | `src/infrastructure/config/storage.py` | нет — значения из окружения; в `prod` обязателен `s3` | `STORAGE_` |
| `RunExecutionConfig` | `src/infrastructure/config/runs.py` | нет — только окружение (`dataclass`, не `BaseAppConfig`) | `SISYPHUS_*` (worker/run) |
| `UiConfig` | `src/infrastructure/config/ui.py` | `config/ui.toml` (данные поставки) | `SISYPHUS_UI_` |
| `I18nConfig` | `src/infrastructure/config/i18n.py` | `config/i18n/{ru,en}.toml` (данные поставки) | нет (тексты не зависят от стенда) |
| `ReflexSettings` | `src/infrastructure/config/reflex.py` | нет — дефолты класса | `SISYPHUS_REFLEX_` |
| `ApiSettings` | `src/infrastructure/config/api.py` | нет — только env и дефолты (лимит `/api/v1`) | `SISYPHUS_API_` |

`RunExecutionConfig` — `frozen dataclass` на `os.getenv`, а не `BaseAppConfig`:
он не участвует в TOML-каталоге и в общем приоритете источников, поэтому в
`tests/contract/test_config_files.py` его нет среди классов `_CLASSES`.

`ApiSettings` — `BaseAppConfig`, но `config_files = ()`: файла `config/api.toml`
нет намеренно, потому что все значения — дефолты класса, а файл из одних дефолтов
замораживает их и валит `test_no_config_file_repeats_only_defaults`. Стенд правит
лимит через `SISYPHUS_API_RATE_LIMIT__ENABLED`,
`SISYPHUS_API_RATE_LIMIT__REQUESTS`,
`SISYPHUS_API_RATE_LIMIT__WINDOW_SECONDS`,
`SISYPHUS_API_RATE_LIMIT__MAX_TRACKED_USERS` (старт `1200/60` — не продуктовый
контракт, а покрытие polling CLI). Окно перепроверки Bearer-токена задаёт
`SISYPHUS_API_TOKEN_RECHECK_SECONDS` (дефолт `5`): в нём проверка считается
подтверждённой без обращения к БД, поэтому это же окно — гарантия задержки
отзыва.

Палитра — набор схем: `config/ui.toml` держит `default_palette = "coral"` и
`[palettes.<имя>.tokens]`. Активная схема отдаёт роли через `UiConfig.tokens`,
поэтому компоненты не знают, какая схема выбрана. Новая схема задаёт только
отличия: недостающие токены приходят из дефолтов, а имена проверяются
(`[a-z][a-z0-9_-]*`). Переопределение на стенде идёт по пути с именем схемы:
`SISYPHUS_UI_PALETTES__CORAL__TOKENS__TEXT_PRIMARY=gray.11`. Плоский
`SISYPHUS_UI_TOKENS__*` из прежней схемы больше не читается: путь обязан
начинаться с имени палитры, поэтому закомментированные
`SISYPHUS_UI_TOKENS__TEXT_PRIMARY` и `SISYPHUS_UI_TOKENS__ACCENT_BRAND` в
шаблоне стенда — напоминание о прежнем пути, а не рабочая настройка. Контраст
проверяется по **каждой** схеме поставки (`test_ui_palette_contrast.py`
параметризован по `palettes`).

Поставка несёт две схемы: **`coral` — основная** (бренд и действие коралловые) и
`graphite` — нейтральная графитовая с синим действием и кораллом только в знаке.
Графит полный, а не набор отличий: половина ролей иначе осталась бы коралловой и
дала бы гибрид. Включается `default_palette = "graphite"` или
`SISYPHUS_UI_DEFAULT_PALETTE=graphite`; основная схема продукта остаётся
`coral`. Кольцо фокуса в обеих схемах графитовое: акцентный фокус читался бы как
действие.

`FeatureConfig` держит tri-state `off | soon | on`: `soon` показывает действие
неактивным («скоро»), `on` включает, `off` убирает. Булев флаг не различает
незаконченную фичу и аварийное отключение. `support_assistant` управляет и
пунктом «Помощь» в рейле, и регистрацией агента поддержки в composition root;
дефолт класса — `off`, поставка включает фичу в `config/features.toml`.
Экстренное выключение — `FEATURES_SUPPORT_ASSISTANT=off`, смена значения
действует после рестарта процесса.

`ScreeningConfig` — выключенный по умолчанию серверный режим pre-filter'а
вызовов инструментов. Файла `config/screening.toml` нет намеренно: все значения
— дефолты класса, а файл из одних дефолтов замораживает их и валит
`test_no_config_file_repeats_only_defaults`. Стенд включает слой через
`SCREENING_*`, задачи адресуются вложенной секцией
(`SCREENING_TASKS__REVIEWER_GATE__ENABLED=true`); назначение, режимы и фазы —
[screening](./screening.md).

Отсутствующий файл — не ошибка: значения берутся из дефолта класса, env или
dotenv-файлов стенда (`environment/`). Файл нужен, когда значение надо
зафиксировать в поставке или менять без правки кода. Полный список файлов и сами дубли контролирует
`tests/contract/test_config_files.py`.

## Профильные оверлеи

Оверлей существует, только если он меняет политику, а не повторяет дефолт
класса. Сейчас их два:

| Файл | Что меняет | Почему не дефолт |
|---|---|---|
| `config/persistence.prod.toml` | `auto_setup = false` | локально схему удобно поднимать самим, в production её меняет release-job |
| `config/tracing.prod.toml` | `required = true` | локально коллектор может быть выключен, в production его недоступность — отказ старта |

In-memory fallback запрещён везде: `allow_in_memory_fallback=false` —
«успешный» ответ в памяти теряется при рестарте, а тестовые процессы собирают
in-memory bundle напрямую. Каталог и дубли контролирует contract-тест: добавил
файл — либо он отличается от дефолта, либо объясни причину исключения.

## Правила работы с конфигурацией

- **Секреты в TOML не хранятся** — только переменные окружения, dotenv-файлы стенда `environment/` (шаблоны в git, личные файлы — нет) или `secrets_dir`. В `config/*.toml` лежат только значения, отличные от дефолта, безопасные примеры и данные поставки.
- **Приоритет источников (от высшего к низшему):** аргументы конструктора (`load(**overrides)`) → переменные процесса → `environment/.env.local` (кроме `APP_ENV=prod`) → `environment/.env.<APP_ENV>` → `environment/.env` → `config/<name>.<profile>.toml` → `config/<name>.toml` → `secrets_dir`. Переменная процесса всегда сильнее файла.
- **Опечатка в верхнеуровневом ключе — ошибка старта.** `BaseAppConfig` проверяет разметку каждого найденного TOML до валидации полей (`validate_toml_keys`), поэтому неизвестная секция не игнорируется молча. Вложенные секции и так `forbid`; проверка не меняет источники значений.
- **Исключение — каталоги интерфейса `config/i18n/*.toml`:** читаются только два
  базовых файла, без env, dotenv, `secrets_dir` и профильных оверлеев. Тексты —
  данные поставки, а не настройка стенда; см. [src_ui_reflex_i18n](./src_ui_reflex_i18n.md).
- **Вложенные секции в env** задаются через разделитель `__`: например, `LLM_OLLAMA__NUM_CTX=16384`, `HTTP_LIMITS__MAX_CONNECTIONS=200`, `AGENT_CAPABILITIES__MODEL_CALL_LIMIT=30`.
- **Колонка UI одна.** `[layout].content_width` задаёт ось ленты, композера и карточек разделов; `chat_max_width`, `composer_max_width`, `welcome_max_width`, `panel_width`, `reading_width` держатся равными ей, `form_width` — осознанное исключение для плотных форм, `workspace_max_width` — предел full-bleed зон. Новая ширина раздела берётся из `[layout]`, а не литералом в компоненте.
- **Словарь кастомных моделей (`LLM_CUSTOM`)** задаётся либо секциями `[custom.<name>]` в `config/llm.toml`, либо одной JSON-переменной окружения (см. [src_infrastructure](./src_infrastructure.md)).
- **Что осознанно оставлено в Python-коде:** типы исключений `RETRY_EXCEPTIONS`, регулярные правила маскирования с Python-валидатором Луна (`src/infrastructure/masking/rules.py`), список `JsonFormatter.RESERVED` (привязан к `stdlib logging`) и bootstrap-константы `app_config.py` (`APP_ENV`, `__`, `***`).

## Инварианты (`check_invariants()`) по слоям

| Конфиг | Проверяемые инварианты |
|---|---|
| `HttpConfig` | `max_keepalive_connections <= max_connections`; `retry_statuses` только в `400..599`; в `prod` обязательны `verify_ssl=True` и `client.verify_ssl=True` |
| `LoggingConfig` | Непустой `name`, валидные имена уровней; в `prod` запрещены `mask=False` и `format='text'` (только JSON с маскированием) |
| `MaskingConfig` | `card_min_digits <= card_max_digits`; заглушки строго формата `<[A-Z_]{2,}>` (для идемпотентности `PLACEHOLDER_RULE`); в `prod` запрещены `key_aware=False` и непустой `disabled_tags` |
| `PhoenixTracingConfig` | Валидный `http(s)` URL; `autostart=True` разрешён только для `local_hosts`; в `prod` запрещены `autostart=True`, `batch=False` и внешний коллектор по `http://`; `ca_certificate` задаёт CA для TLS-прокси |
| `AgentRuntimeConfig` | `subagent_recursion_limit <= recursion_limit`, если оба заданы (иначе бюджет шагов вычисляется по графу); `capabilities.summarization_keep < capabilities.summarization_trigger`; бюджеты `max_total_tokens`/`max_wall_clock_sec`/`max_cost_usd` > 0 |
| `HarnessConfig` | Для секции с `family="qwen3"` (в любой секции провайдера) обязательны `tool_call_format="hermes"` и `forbid_react_stopwords=True`; секция `ollama` допускает любое семейство; для `mistral` — `strict_json_schema=True`; для `codestral` — `supports_tool_calling=False`; `family` остальных секций совпадает с её именем |
| `LLMConfig` | `default_provider` присутствует среди известных профилей; нет конфликта имён `custom` со встроенными; ключи `[models.*]` и `[capabilities.*]` ссылаются на известный провайдер; аргументы поддержаны его видом; `omit` не выходит за managed-набор; `params` не перекрывает типизированные аргументы и SDK-алиасы; `capabilities.default` входит в `levels`; в `prod` активный внешний `ApiProviderProfile` обязан иметь `api_key` |
| `MemoryConfig` | `pinned_enabled` требует `read_enabled`; `semantic_candidates_enabled`/`episodic_enabled`/`procedural_enabled`/`llm_extractor_enabled` требуют `write_enabled`; все флаги по умолчанию `false` |
| `StorageConfig` | в `prod` обязательны `backend='s3'` и `allow_db_fallback=False`; `backend='s3'` требует endpoint, access key и secret key |
| `UiConfig` | Нативные props темы — только допустимые значения Radix; геометрия/радиусы/размеры шрифта — `CssLength` (число с единицей); трекинг — `LetterSpacing` (`em`-число); тени — `CssShadow` (слои фиксированной формы, без произвольного CSS); `typography.line_height` в `0.8..3`; токены — `"<палитра>.<оттенок 1..12>"`, неизвестное имя токена отклоняется, частичный набор дополняется умолчаниями |
| `I18nConfig` | Ровно локали `SUPPORTED_LOCALES`; ключи и `{placeholders}` совпадают между RU/EN; `errors.*` покрывает все коды `ApplicationError`; пустые и необрезанные значения запрещены; оба TOML-файла обязательны, env и профильные оверлеи отключены |
| `ReflexSettings` | `follow_timeout_seconds > stall_seconds`; `0.05 <= poll_interval_active_seconds <= poll_interval_seconds` (проверяются оба конца: слишком частый опрос и «ускоряющий» интервал, который на деле медленнее базового); `history.page_size` в `1..500` |
| `MCPConfig` | имена серверов уникальны; `default_deny=false` запрещён; `user_connectors_enabled` не зависит от админского `enabled` |
| `ScreeningConfig` | `mode='enforce'` в v1 отвергается; включённая задача требует `enabled=true`; `content_mode='text'` требует `backend='typesafe'`; `typesafe` требует `base_url` со схемой `https` вне loopback-хоста |

## `general_purpose_subagent`: два переключателя

Встроенного `general-purpose` саб-агента включает capability
`AgentCapabilities.general_purpose_subagent` (`config/agents.toml`,
`[capabilities]`): сборка графа вставляет его спек в `subagents=` до вызова
`create_deep_agent`. Поле `HarnessSection.enable_general_purpose_subagent`
(`config/harness.toml`) — независимый фолбэк: через
`HarnessProfile.general_purpose_subagent.enabled` оно доезжает до `deepagents`,
и `create_deep_agent` сам добавляет саб-агента, если спека с таким именем ещё
нет. Поэтому явный спек из capability сильнее, а harness-поле работает, когда
capability выключена; при `HARNESS_ENABLED=false` профиль принудительно ставит
`enabled=false`. В поставке `config/harness.toml` ключа нет, действует дефолт
`false`.

## Dotenv стенда: `environment/`

Переменные окружения не читаются из корня репозитория: файлы стенда живут в
`environment/`, отдельно от файлов поставки.

| Файл | В git | Роль |
|---|---|---|
| `environment/.env.local.sample` | да | рабочий локальный профиль и справочник ключей; его копирует `make env` |
| `environment/.env.prod` | да | несекретные prod-значения и заглушки секретов; реальные значения — в окружении стенда |
| `environment/.env.local` | нет | личный local-оверлей разработчика |
| `.env` (корень) | нет | legacy: читается, только пока в `environment/` нет ни одного файла, с WARNING |

Приоритет (высокий → низкий): переменные процесса → `.env.local` (кроме
профиля `prod`) → `.env.<APP_ENV>` → `.env`. Набор файлов собирает
`resolve_env_files` (`src/infrastructure/config/env.py`), и его же использует
`BaseAppConfig`, поэтому процессы не расходятся в том, что читают. Пути
якорятся к корню репозитория, а не к текущему каталогу: `APP_CONFIG_DIR`
переключает только каталог TOML.

`APP_ENV` (`local|test|prod`) — единственный флаг профиля, и он задаётся только
процессом: shell, compose `environment`, Docker `ARG`/`ENV`, CI. Значение
`APP_ENV` внутри dotenv-файла игнорируется с WARNING `app_env_in_file`: профиль
выбирает набор файлов до их чтения, иначе `.env.local` зафиксировал бы профиль
раньше, чем выбран `.env.<profile>`. В профиле `prod` локальный оверлей не
читается вовсе (`dotenv_local_ignored_in_prod`): личный файл не должен менять
production-стенд.

Что попадает в env, а что в TOML: env — граница запуска (DSN и креды, адреса и
порты, CORS, режим исполнения, cookie/TLS, флаги регистрации, публичный адрес
UI, версия сборки) и секреты. TOML — поведение и лимиты (retention, бюджеты
агента, маскирование, UI-токены, логирование, пул, таймауты). Одно значение в
двух местах запрещено; состав ключей шаблона и этой таблицы сверяет
`tests/contract/test_env_files.py`.

## Шифрование секретов в env-файлах

Секреты в `.env.local`/`.env.prod` хранятся как `enc:<token>`: значение
зашифровано Fernet (AES-128-CBC + HMAC-SHA256), а ключ выводится из
`APPLICATION_KEY` через scrypt с постоянной солью приложения. Мастер-ключ
задаётся только процессом (shell, compose `environment`, секрет-стор) и никогда
не пишется в файлы стенда и в git.

- **Что шифруется.** Имена по правилу `looks_secret`: `*_API_KEY`, `*_TOKEN`,
  `*_SECRET`, `*_PASSWORD`, `*_PASS`, `*_DSN`, `*_DATABASE_URL`, `DATABASE_URL`,
  `LLM_CUSTOM`. Исключения — переменные, которые читают compose и тесты до
  загрузчика: `POSTGRES_PASSWORD`, `PHOENIX_SQL_DATABASE_URL`,
  `SISYPHUS_TEST_DATABASE_URL`.
- **Где расшифровывается.** `load_env_files` расшифровывает только прочитанные
  ключи; поля конфигурации — в `model_validator(mode='after')` (`BaseAppConfig`
  и вложенные секции). Глобального прохода по окружению нет: он задевал бы
  секреты другого профиля и падал на чужом ключе. Прямые читатели алиасов
  (`EXA_API_KEY`) расшифровывают значение сами.
- **Отказ.** Зашифрованное значение без `APPLICATION_KEY` или с чужим ключом —
  ошибка старта с именем переменной; шифротекст не уходит провайдеру как ключ.
- **Инструмент.** `APPLICATION_KEY=... uv run python scripts/ops/secrets.py
  {status|encrypt|decrypt} [файлы]`: `status` показывает имена и состояние без
  значений и возвращает 1, если есть открытые секреты; `encrypt`/`decrypt`
  пишут на месте, оставляя `.bak-<время>`, либо в отдельный файл (`-o`).
- **Ротация.** Расшифровать `decrypt`, сменить `APPLICATION_KEY`, снова
  `encrypt`. Старый шифротекст после смены ключа не читается — это ожидаемо.
- **Граница.** Это защита хранения, а не от захвата процесса: работающее
  приложение умеет расшифровывать. `.bak`-копии содержат старые значения —
  удаляйте их после проверки.

## Deployment env (не TOML)

Часть эксплуатационных ручек задаётся только окружением: это граница запуска, а
не поведение подсистемы. Полный перечень — объединение `environment/.env.local.sample`
и `environment/.env.prod`; здесь —
смысл групп.

| Переменные | Смысл |
|---|---|
| `DATABASE_URL`, `PERSISTENCE_DSN` | DSN runtime-роли; `PERSISTENCE_DSN` сильнее `DATABASE_URL` |
| `MIGRATION_DATABASE_URL`, `RUNTIME_DB_USER` | DSN release-роли для миграций и имя runtime-роли для грантов |
| `SISYPHUS_WORKER_LOCK_DSN` | прямой DSN для session advisory lock (мимо PgBouncer) |
| `POSTGRES_PASSWORD` | пароль dev-контейнера; читает compose-интерполяция, не приложение |
| `SISYPHUS_TEST_DATABASE_URL` | выделенная БД для integration-тестов, которые пишут данные |
| `CHECKPOINT_METRICS_DATABASE_URL`, `DURABILITY_DATABASE_URL`, `PREFLIGHT_DATABASE_URL` | read-only DSN замеров checkpoint, durability и HA/PITR preflight |
| `PHASE4_DATABASE_URL`, `GRAPH_LOAD_DATABASE_URL`, `UPGRADE_SMOKE_DATABASE_URL`, `BACKFILL_DATABASE_URL` | одноразовые БД триггеров фазы 4, нагрузочного графа, проверки апгрейда схемы и backfill исходных файлов в S3 |
| `REPLAY_DELETIONS_DATABASE_URL`, `RESTORE_DRILL_SOURCE_DATABASE_URL`, `RESTORE_DRILL_TARGET_DATABASE_URL`, `SISYPHUS_PG_CLIENT_CONTAINER` | replay реестра удалений и restore drill: source/target — разные БД, клиент `pg_dump` той же мажорной версии |
| `SISYPHUS_DELETION_LEDGER_DIR`, `SISYPHUS_SKIP_DELETION_REPLAY` | append-only реестр удалений вне окна БД и осознанный пропуск replay после restore |
| `SISYPHUS_BACKUP_RETENTION_DAYS`, `SISYPHUS_BACKUP_MAX_AGE_HOURS`, `SISYPHUS_ARCHIVE_MAX_AGE_SECONDS`, `DURABILITY_MAX_LAG_SECONDS`, `MAX_DEAD_TUPLES`, `DURABILITY_REQUIRE_REPLICA` | сроки хранения копий/архива и пороги durability-проб |
| `PERSISTENCE_SCHEMA_NAME`, `PERSISTENCE_AUTO_SETUP`, `PERSISTENCE_ALLOW_IN_MEMORY_FALLBACK`, `PERSISTENCE_POOL__PREPARED_STATEMENTS` | схема LangGraph, запрет самостоятельного DDL и отключение prepared statements для PgBouncer |
| `SISYPHUS_RUN_EXECUTION_MODE` | `worker` — единственный режим исполнения; `inprocess` — деградация без PostgreSQL, ход отклоняется |
| `SISYPHUS_WORKER_MAX_CONCURRENT_RUNS`, `SISYPHUS_MAX_ACTIVE_RUNS_PER_USER`, `SISYPHUS_WORKER_ALLOW_MULTIPLE` | слоты на процесс (в compose — 10), лимит `running` на пользователя, несколько run-worker'ов на одной БД |
| `SISYPHUS_WORKER_POLL_SECONDS`, `SISYPHUS_WORKER_LEASE_SECONDS`, `SISYPHUS_WORKER_CLAIM_BATCH`, `SISYPHUS_WORKER_DELTA_FLUSH_MS`, `SISYPHUS_WORKER_DRAIN_SECONDS`, `SISYPHUS_WORKER_ID` | ритм опроса, lease и heartbeat, размер claim-пачки, потолок паузы между записями батчированных дельт (мс, `0` — только порог символов), дожитие по SIGTERM, имя владельца запуска |
| `SISYPHUS_APPROVAL_TTL_HOURS`, `SISYPHUS_UNIFIED_TASK_WORKER` | срок жизни HITL-proposal и режим единого run+memory worker'а |
| `LLM_SERVER_PROVIDER__ENABLED`, `LLM_SERVER_PROVIDER__LABEL`, `LLM_SERVER_PROVIDER__BASE_URL`, `LLM_SERVER_PROVIDER__MODEL`, `LLM_SERVER_PROVIDER__API_KEY`, `LLM_SERVER_PROVIDER__HEADERS`, `LLM_SERVER_PROVIDER__USER_AGENT` | серверный OpenAI-совместимый провайдер: каталог `GET {base_url}/models` наполняет выбор модели в UI; заголовки и `User-Agent` — для шлюзов, требующих id сессии; ключ только в окружении |
| `LLM_DEFAULT_PROVIDER`, `LLM_OLLAMA__MODEL`, `LLM_OLLAMA__BASE_URL`, `LLM_OLLAMA__NUM_CTX`, `LLM_OLLAMA__KEEP_ALIVE`, `LLM_OLLAMA__NUM_PREDICT`, `LLM_OLLAMA__REASONING`, `LLM_MISTRAL__MODEL`, `LLM_MISTRAL__API_KEY`, `LLM_CUSTOM` | выбранный провайдер, ключ внешнего провайдера, JSON кастомных провайдеров; локальная модель Ollama (`LLM_OLLAMA__*`) — закомментированный opt-in пример, а не активный дефолт поставки |
| `LLM_MODELS` | аргументы генерации по моделям одной JSON-переменной (`{"openai:gpt-5.5": {"omit": ["temperature","top_p"]}}`); отдельные поля `[models.*]` задаются только в TOML |
| `LLM_CAPABILITIES` | ручные reasoning-возможности одной JSON-переменной (`{"openai:gpt-5.5": {"supported": true, "levels": ["low","medium","high"]}}`); сильнее live-скаутинга |
| `HARNESS_ENABLED`, `HARNESS_EXCLUDE_EXECUTE_BY_DEFAULT`, `HARNESS_THINK__ENABLED`, `HARNESS_APPLY_RUN_REASONING` | флаги harness-профиля; бюджеты `think` задаются в секции провайдера; `HARNESS_APPLY_RUN_REASONING=false` отключает per-run reasoning middleware |
| `AGENT_MAX_SUBAGENT_DEPTH`, `AGENT_TRACING` | глубина делегирования и включение трейсинга агента |
| `AGENT_CRITICAL_RUBRIC_ENABLED` | opt-in критической rubric-проверки агента; по умолчанию `false` |
| `FEATURES_SUPPORT_ASSISTANT` | `off`/`soon`/`on` для пункта «Помощь» и агента поддержки; поставка включает `on` в `config/features.toml`, смена действует после рестарта |
| `SUPPORT_GITHUB__ENABLED`, `SUPPORT_GITHUB__REPO`, `SUPPORT_GITHUB__LABELS`, `SUPPORT_GITHUB__API_URL`, `SUPPORT_GITHUB__TIMEOUT_SEC` | публикация обращений: репозиторий `owner/name`, метки, API и таймаут; поставка — `config/support.toml` |
| `SUPPORT_GITHUB__TOKEN` | PAT с правом Issues: write только на репозиторий поддержки; только env/secrets, не TOML и не логи |
| `SEARCH_ENABLED`, `SEARCH_DDG_ENABLED`, `SEARCH_DDG_FALLBACK_BACKEND`, `SEARCH_DDG_WIKIPEDIA_REGION`, `SEARCH_EXA_ENABLED`, `SEARCH_EXA_API_KEY` | политика веб-поиска, резервный движок ddgs, язык Википедии и ключ Exa (допустим алиас `EXA_API_KEY`) |
| `SPEECH_ENABLED`, `SPEECH_MODEL`, `SPEECH_DEVICE`, `SPEECH_COMPUTE_TYPE`, `SPEECH_CPU_THREADS`, `SPEECH_NUM_WORKERS`, `SPEECH_BEAM_SIZE`, `SPEECH_VAD_FILTER`, `SPEECH_LANGUAGE`, `SPEECH_MAX_AUDIO_BYTES`, `SPEECH_MAX_AUDIO_SECONDS` | локальное распознавание речи: модель Whisper и точность CTranslate2, потоки CPU, ширина луча, отсечение тишины, язык записи и пределы аудио |
| `PHOENIX_ENABLED`, `PHOENIX_REQUIRED`, `PHOENIX_AUTOSTART`, `PHOENIX_FEEDBACK_ANNOTATIONS_ENABLED` | выключатель трейсинга, отказ вместо деградации, in-process коллектор для локального стенда; opt-in отправка оценок ответов HUMAN-аннотациями по `trace_id` запуска (по умолчанию `false`, требует `PHOENIX_ENABLED=true`) |
| `PHOENIX_COLLECTOR_ENDPOINT`, `PHOENIX_PROJECT_NAME`, `PHOENIX_SERVICE_NAME` | адрес коллектора, проект и `service.name` спанов (`sisyphus-worker`/`sisyphus-memory-worker`; UI спаны не отправляет) |
| `PHOENIX_BATCH`, `PHOENIX_BATCH_SCHEDULE_DELAY_MS`, `PHOENIX_PERIODIC_FLUSH_INTERVAL_MS` | пакетный экспорт, период фонового батча и принудительный flush по таймеру |
| `PHOENIX_API_KEY`, `PHOENIX_CA_CERTIFICATE`, `OTEL_EXPORTER_OTLP_CERTIFICATE` | ключ self-hosted инстанса и CA TLS-прокси (health-check и экспортёр) |
| `PHOENIX_SQL_DATABASE_URL`, `PHOENIX_ENABLE_AUTH` | хранилище коллектора (отдельная БД/SQLite) и auth; читает compose, не приложение |
| `SISYPHUS_VERSION` | версия сборки в `service.version` спанов и в поле `env`-логов процесса (build-arg, дефолт `dev`) |
| `SISYPHUS_SESSION_COOKIE_SECURE` | `Secure`/`__Host-` cookie; в prod только `1`, `0` — plain-HTTP стенд |
| `REFLEX_SECRET_KEY` | подпись сессионных cookie Reflex 0.12: один случайный ключ ≥32 байт на все backend-реплики; без него рестарт сбрасывает state вкладок, а реплики отвергают сессии друг друга; реальное значение — только env/секрет-стор, в git заглушка |
| `SISYPHUS_BOOTSTRAP_USERNAME`, `SISYPHUS_BOOTSTRAP_PASSWORD`, `SISYPHUS_BOOTSTRAP_USER_ID`, `SISYPHUS_BOOTSTRAP_ROLE`, `SISYPHUS_BOOTSTRAP_ALLOW_ADMIN` | bootstrap-пользователь для локального стенда; в prod запрещён preflight'ом |
| `SISYPHUS_REGISTRATION_ENABLED`, `SISYPHUS_REGISTRATION_ALLOW_PUBLIC` | публичная регистрация: в prod только оба флага вместе |
| `SISYPHUS_BACKEND_HOST`, `SISYPHUS_BACKEND_PORT`, `SISYPHUS_CORS_ALLOWED_ORIGINS` | периметр UI: loopback по умолчанию, порт `8913`, явный allowlist origin'ов |
| `SISYPHUS_UI_BRAND__PUBLIC_BASE_URL` | публичный адрес стенда для canonical/og |
| `SISYPHUS_UI_THEME__ACCENT_COLOR`, `SISYPHUS_UI_PALETTES__CORAL__TOKENS__TEXT_PRIMARY`, `SISYPHUS_UI_PALETTES__CORAL__TOKENS__ACCENT_BRAND`, `SISYPHUS_UI_LAYOUT__CHAT_MAX_WIDTH`, `SISYPHUS_UI_TYPOGRAPHY__LINE_HEIGHT` | отладочные override темы, токенов, геометрии и типографики; поставка — `config/ui.toml`. Токен адресуется только через имя палитры: плоский `SISYPHUS_UI_TOKENS__*` не читается |
| `SISYPHUS_REFLEX_FOLLOWER__POLL_INTERVAL_SECONDS`, `SISYPHUS_REFLEX_FOLLOWER__POLL_INTERVAL_ACTIVE_SECONDS`, `SISYPHUS_REFLEX_WATCHER__POLL_INTERVAL_SECONDS`, `SISYPHUS_REFLEX_WATCHER__RECONNECT_MAX_INTERVAL_SECONDS`, `SISYPHUS_REFLEX_HISTORY__PAGE_SIZE`, `SISYPHUS_REFLEX_ACTIVITY__EXPANDED_BY_DEFAULT`, `SISYPHUS_REFLEX_SHARING__ENABLED` | override follower/watcher/history/activity/sharing; базовый ритм опроса и ускоренный, пока пишется ответ (`0.4`/`0.12` с, второй не больше первого); watcher читает state-endpoint раз в секунду с потолком backoff `5` с (потолок не ниже базы); дефолты — в `ReflexSettings` |
| `MEMORY_READ_ENABLED`, `MEMORY_WRITE_ENABLED`, `MEMORY_PINNED_ENABLED`, `MEMORY_EPISODIC_ENABLED`, `MEMORY_SEMANTIC_CANDIDATES_ENABLED`, `MEMORY_PROCEDURAL_ENABLED`, `MEMORY_LLM_EXTRACTOR_ENABLED` | флаги памяти для локальной проверки; дефолты `false`. `pinned` требует `read`, остальные — `write`; `episodic` пишет без подтверждения, `llm_extractor` при недоступной модели деградирует на детерминированный baseline |
| `MEMORY_WORKER_POLL_SECONDS`, `MEMORY_WORKER_RECONCILE_SECONDS`, `MEMORY_WORKER_EXPIRE_SECONDS`, `MEMORY_WORKER_PROCESS_BATCH`, `MEMORY_WORKER_RECONCILE_LIMIT` | цикл memory-worker'а: опрос очереди (2 с), reconcile потерянных jobs (60 с), TTL памяти (300 с), размер batch обработки (10) и лимит reconcile (20); значения по умолчанию сохраняют прежнее поведение |
| `MCP_ENABLED`, `MCP_USER_CONNECTORS_ENABLED`, `MCP_TOOL_SEARCH_ENABLED`, `MCP_TOOL_SEARCH_NATIVE_ENABLED` | выключатель MCP и пользовательских коннекторов (оба `false`); мастер-выключатель поиска по MCP-инструментам (`true` при наличии MCP); opt-in provider-native поиска (по умолчанию `false`; только сертифицированный прямой OpenAI/Anthropic и без `fallback_providers`, иначе bind-ветка) |
| `NOTIFICATIONS_ENABLED` | колокольчик уведомлений: без флага нет ни иконки, ни записи событий |
| `SCREENING_ENABLED`, `SCREENING_MODE`, `SCREENING_BACKEND`, `SCREENING_BASE_URL`, `SCREENING_API_KEY`, `SCREENING_TIMEOUT_MS`, `SCREENING_MAX_CALLS_PER_RUN`, `SCREENING_SAMPLE_RATE`, `SCREENING_CONTENT_MODE`, `SCREENING_TASKS__REVIEWER_GATE__ENABLED` | pre-filter вызовов инструментов: мастер-флаг, режим (в v1 только `shadow`), бэкенд и адрес typesafe-endpoint, таймаут и пределы оценок на запуск, egress структурой/текстом, включение задачи по инструменту; поставка выключена |
| `SANDBOX_ENABLED`, `SANDBOX_PROVIDER`, `SANDBOX_IMAGE`, `SANDBOX_FALLBACK_TO_VFS`, `SANDBOX_MEMORY_LIMIT`, `SANDBOX_CPU_LIMIT`, `SANDBOX_PIDS_LIMIT`, `SANDBOX_COMMAND_TIMEOUT_SEC`, `SANDBOX_E2B_API_KEY`, `SANDBOX_E2B_TEMPLATE`, `SANDBOX_E2B_TIMEOUT_SEC`, `SANDBOX_DOCKER_BIN` | опциональный материализованный sandbox-workspace: включение (только local/test), провайдер `docker`/`e2b`, образ, откат на VFS, лимиты контейнера, E2B-ключ (секрет) и шаблон, путь к Docker CLI; `SANDBOX_ENABLED` в production запрещён |
| `SISYPHUS_WSL_DISTRO` | WSL-дистрибутив для release БД с Windows-хоста |

`PersistenceConfig` дополнительно принимает
`PERSISTENCE_POOL__PREPARED_STATEMENTS=false` — отключает server-side prepared
statements для PgBouncer без их поддержки. `PHOENIX_CA_CERTIFICATE` относится к
`PhoenixTracingConfig`; в TOML он не хранится, потому что путь задаёт окружение.

## Объектное хранилище (`STORAGE_`)

Режим и подключение читает `src/infrastructure/config/storage.py`; файла
`config/storage.toml` нет, значения приходят из окружения стенда. Продуктовой
загрузки документов в базе нет: `S3ObjectStore` — опциональный адаптер-задел
под тяжёлые вложения (`ObjectStorePort` в domain), подключаемый при `s3`.
Подробности — [src_infrastructure_storage](./src_infrastructure_storage.md).

| Переменные | Смысл |
|---|---|
| `STORAGE_BACKEND` | `postgres` (по умолчанию; объектный адаптер выключен) или `s3`; в `prod` инвариант требует `s3` |
| `STORAGE_TTL_DAYS` | TTL объектов бакета (по умолчанию 3 дня, синхронно с lifecycle) |
| `STORAGE_ALLOW_DB_FALLBACK` | Запасной флаг для dev; в `prod` запрещён инвариантом (отдельного БД-адаптера объектов нет) |
| `STORAGE_S3__ENDPOINT_URL`, `STORAGE_S3__BUCKET`, `STORAGE_S3__ACCESS_KEY`, `STORAGE_S3__SECRET_KEY`, `STORAGE_S3__REGION`, `STORAGE_S3__ADDRESSING_STYLE`, `STORAGE_S3__CA_PATH` | Подключение к S3-совместимому хранилищу (SeaweedFS): endpoint, бакет, креды, регион, `path`-style адресация и CA для TLS; секреты — только окружение или `enc:` |
| `SISYPHUS_S3_ACCESS_KEY`, `SISYPHUS_S3_SECRET_KEY` | Креды контейнера SeaweedFS для compose, а не настройки приложения: сервис читает `STORAGE_S3__*` |

## Предохранители, которые живут в конфиге

- `SearchConfig.max_query_chars` (дефолт 300) проверяется в `WebSearchService`
  до обращения к провайдеру: длинный запрос отклоняется с `invalid_command` и не
  тратит квоту разговора, поэтому цена и риск утечки PII не растут вместе с
  текстом. Схема инструмента `search_public_web` держит только верхнюю границу
  поля (2000), единый предел задаёт конфиг.
- `HarnessConfig` содержит только поведенческие правила: флаги middleware,
  `excluded_tools`/`excluded_middleware` и тексты промпт-суффиксов. Значения,
  которые не читались (`parallel_tool_calls`, `max_sequential_tool_calls`,
  `tool_token_limit_before_evict`, `recommended_ctx_min/max`, глобальные
  `[think].max_*`), удалены из модели и файла: мёртвый ключ выглядит как
  настройка, но ничего не меняет.

## UI-конфигурация: что где лежит

- `config/ui.toml` — тема, семантические токены, геометрия shell, размерные
  шкалы, бренд и параметры markdown-типографики. Токены не хранят произвольный
  CSS: только палитра Radix и оттенок. Для текста используются оттенки 11–12:
  9–10 в Radix предназначены для solid-фонов, а не для мелких подписей. Адаптер
  `src/ui_reflex/design/theme.py` превращает токены в `--sis-*`, а
  `design/markdown.py` — в стили ответов ассистента.
- Размеры — отдельные секции, а не `[tokens]`: `[sizes]` (площадь клика и высота
  плотной строки), `[icons]` (глифы `rx.icon(size=...)`), `[borders]`,
  `[layers]` (порядок наложения, проверяется `check_invariants`),
  `[motion]`. Секции с длиной принимают только px: `em` зависел бы от кегля
  наследника; трекинг букв (`[typography].eyebrow_tracking`/`title_tracking`)
  проверяется отдельным `em`-типом. Цветовой словарь `TokenName`/`TokenVars`
  остаётся закрытым — размер туда не входит.
- Геометрия общих блоков — в `[layout].drawer_padding` (шторки истории,
  инспектора и мобильного меню), `[typography]` (`title_line_height`,
  `heading_line_height` вместе с трекингом) и `[components]` (`popover_width`,
  `inline_field_width`, `template_field_width`, `support_widget_width`,
  `support_widget_height`). Эти поля не переопределяют вёрстку конкретного
  экрана: их читают `LAYOUT`, `TYPE` и `COMPONENTS` из
  `src/ui_reflex/design/layout.py`.
- `config/reflex.toml` не нужен: `ReflexSettings` держит те же значения в
  дефолтах (`follower`, `history`, `activity`, `sharing`). Файл создаётся, только
  если политику нужно зафиксировать в поставке или оверлее. Поля `rx.Config`
  (порты, CORS, state manager, plugins) сюда не переезжают: у них другая граница
  применения и отдельная effective-валидация.
- `src/infrastructure/config/retention.py` — метаданные сроков хранения для
  раздела «Настройки»: ключи подписей i18n и метки `db/catalog.toml`; русские и
  английские тексты — в `config/i18n/*.toml` (`settings.retention_*`),
  форматирование — в `src/ui_reflex/workspace/components/settings.py`.
  Contract-тест не даёт срокам разойтись с каталогом, i18n-тест — потерять
  подписи.
- Значения по умолчанию в моделях воспроизводят вид приложения до выноса в
  конфиг; тест `tests/unit/infrastructure/test_ui_config.py` сверяет TOML с
  умолчаниями, чтобы источники не расходились.
- Новые env-переменные — `SISYPHUS_UI_*` и `SISYPHUS_REFLEX_*` (вложенность
  через `__`), примеры в `environment/.env.local.sample`.
