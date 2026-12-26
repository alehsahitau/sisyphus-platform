# src/infrastructure — config, logging, masking, http и адаптеры портов

Технический фундамент и адаптеры. Пакеты `utils` в проекте **ликвидированы**:
новые модули создаются только в профильных пакетах.

```text
src/infrastructure/
├── config/
│   ├── app_config.py   # BaseAppConfig, ConfigSection, Environment, detect_profile, from_env_mapping
│   ├── env.py          # load_env_file() и resolve_env_value() (прямой python-dotenv) для entrypoint'ов и ops
│   ├── runs.py         # RunExecutionConfig (режим inprocess/worker, lease, TTL)
│   ├── runtime_env.py  # RuntimeEnvConfig (SISYPHUS_): bootstrap, cookie, recheck, PDF-шрифт, версия
│   ├── ui.py           # UiConfig (SISYPHUS_UI_, config/ui.toml): тема, токены, геометрия, размеры
│   ├── i18n.py         # I18nConfig (config/i18n/*.toml): каталоги RU/EN, без env и профилей
│   ├── i18n_files.py   # загрузка/установка файлового каталога в application (`install_catalog_files`)
│   ├── api.py          # ApiSettings (SISYPHUS_API_): лимит запросов `/api/v1`
│   ├── registration.py # политика публичной регистрации (non-prod on, prod двумя флагами)
│   ├── features.py     # FeatureConfig (FEATURES_): tri-state off/soon/on
│   ├── file_memory.py  # FileMemoryConfig (FILE_MEMORY_): память, куратор, user skills, product
│   ├── notifications.py # NotificationsConfig (NOTIFICATIONS_): выключатель и размер страницы
│   ├── observability.py # ObservabilityConfig (OBSERVABILITY_) и совместимый PhoenixTracingConfig
│   ├── retention.py    # метаданные сроков хранения: ключи i18n и метки db/catalog.toml
│   ├── secrets.py      # шифрование секретов enc: в env-файлах (Fernet + APPLICATION_KEY)
│   ├── secrets_vault.py # SecretsVaultConfig (SECRETS_VAULT_): KEK env, активная версия, fail-closed
│   ├── screening.py    # ScreeningConfig (SCREENING_): режим, backend и задачи pre-filter
│   ├── speech.py       # SpeechConfig (SPEECH_): локальный STT (модель, потоки, пределы)
│   ├── storage.py      # StorageConfig (STORAGE_): backend postgres/s3, TTL байтов, креды S3
│   ├── support.py      # SupportConfig (SUPPORT_): GitHub-обращения поддержки и PAT
│   └── reflex.py       # ReflexSettings (SISYPHUS_REFLEX_): follower, watcher, history
├── storage/
│   ├── object_store_s3.py # S3ObjectStore: path-style boto3, идемпотентные delete/exists
│   ├── memory_content_s3.py # MemoryContentPort: UTF-8 Markdown в S3 (память/inbox/skills)
│   ├── user_memory_backend.py # read-only /memory/ активной ревизии
│   ├── user_skills_backend.py # read-only /skills/user/ (SKILL.md)
│   └── user_input_backend.py # read-only /input/ исходных файлов (заявленный TTL 3 дня)
├── observability/      # SPI backend'ов, OTLP, Phoenix/Langfuse/MLflow/Opik и generic feedback
├── sandbox/            # опциональный Docker/E2B workspace + VFS-fallback
├── support/            # DocsCatalogPort и UserDocsService (справка)
├── logging/
│   ├── settings.py     # LoggingConfig (LOG_)
│   ├── detail.py       # masked_error_detail: маскирование и предел выдержки
│   └── logger.py       # setup_logging, get_logger, ContextLogger, MaskingFilter
├── masking/
│   ├── settings.py     # MaskingConfig (MASK_)
│   ├── rules.py        # MaskRule, SECRET_RULES, PII_RULES, STRICT_RULES, Луна
│   └── masker.py       # Masker, mask_text, mask_data
├── http/               # HttpConfig (HTTP_), httpx-фабрика, SSRF-гард, браузерный рендер
├── search/             # SearchConfig (SEARCH_), провайдеры ddgs/Exa, пределы выдачи
├── llm/                # пользовательские модели и каталог моделей
├── github/
│   └── issues.py       # GitHubIssuesClient: create/find issue без логирования токена и тела
├── screening/          # gateway, fake-модель, observer и runtime-policy pre-filter'а
├── speech/
│   └── transcriber.py  # WhisperTranscriber: faster-whisper int8 на CPU, без хранения аудио
├── mcp/                # MCP-клиент, discovery, egress-guard токена и редактирование ответа
├── agent_runtime/      # executor, executor_support, projection, stream_helpers, budget, status, file_memory_context, memory_curator, skill_curator, memory_flush
├── security/           # InMemoryLoginThrottle; Secret Vault (KekProvider/EnvKekProvider, EnvelopeSecretCipher); SecretRedactor/StreamingSecretRedactor
├── mail/               # доставка reset-ссылок: dev inline / production mail_not_configured
├── persistence/        # PostgreSQL-адаптеры app.* и LangGraph-схемы
└── runtime.py          # run_compatible(), RecoveringSelectorEventLoop, create_selector_loop()
```

## Канонические импорты

```python
from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection
from src.infrastructure.logging import get_logger, setup_logging
from src.infrastructure.masking import mask_data, mask_text
from src.infrastructure.http.http_factory import create_async_http_factory
```

Не импортируй из `src.utils.*` или `src.infrastructure.utils.*` и не создавай эти
директории заново.

## 0. Публичный веб: HTTP и браузер

```text
HttpPublicWeb ──┐
                ├─ RenderedPublicWeb ─ PublicWebPort
PlaywrightPublicWeb ─┘
```

- `url_guard.UrlGuard` — один набор правил на оба транспорта: только http/https,
  порты 80/443, запрет логина в URL, localhost/private/link-local/metadata,
  DNS-резолв с TTL-кэшем (30 с), а не бессрочной мемоизацией.
  Список запрещённых имён приходит из `domain.net_policy`: та же проверка
  закрывает пользовательский LLM-провайдер и MCP-сервер.
  `extra_allowed_hosts` (`host` или `host:port`) — исключение только для тестов
  и локальной разработки; в production пуст.
- **Остаточный риск.** Проверка DNS и сетевое соединение не атомарны: TLS и
  сетевой периметр могут остановить конкретную атаку, но прикладной гард не
  заменяет egress-изоляцию (private/loopback/metadata deny) для Chromium и MCP.
  Это эксплуатационное требование, а не гарантия приложения.
- `HttpPublicWeb` — httpx, ручные redirect'ы, лимиты 2 МБ / 20k символов по
  умолчанию из `HttpConfig` (`max_response_bytes`, `allowed_mime_types`,
  `user_agent`, `timeout`), `trust_env=False`, без cookies. Текст декодируется
  по charset заголовка, затем HTML `<meta>`, иначе UTF-8. Метаданные помечают
  `render_engine='http'`.
- `PlaywrightPublicWeb` — headless Chromium: навигация и чтение, **без кликов и
  ввода**. Тот же гард применяется к каждому запросу страницы (включая
  субресурсы и redirect'ы), разрешены только `GET`/`HEAD`/`OPTIONS`; `POST` и
  другие изменяющие методы обрываются. Контекст и страница одноразовые и без
  профиля, но Chromium и Playwright-соединение переиспользуются процессом:
  связка живёт на выделенном browser loop в отдельном потоке (Proactor на
  Windows, selector на остальных платформах), чтобы основной selector-loop
  приложения с async `psycopg` не лишал Playwright subprocess-транспорта.
  Вызовы уходят туда через `run_coroutine_threadsafe` + `wrap_future` без
  блокировки вызывающего loop; холодный запуск лениво сериализован, после
  потери соединения/сбоя навигации браузер сбрасывается и перезапускается.
  На каждый контекст заново навешиваются HTTP-route и WebSocket-guard
  (fail-closed без `route_web_socket`); закрытие браузера/контекста/страницы
  ограничено таймаутом, `aclose()` закрывает браузер и Playwright на browser
  loop и останавливает поток (идемпотентно), следующий `fetch` поднимает его
  снова. Возвращает `page_signals` (`closed`, `closed_markers`,
  `apply_available`) — эвристику по тексту, а не юридически точный статус
  страницы.
- `RenderedPublicWeb` — HTTP-first: браузер включается только когда HTTP-текст
  короче `[browser].min_text_chars`, то есть страница почти наверняка
  клиентская. Сбой браузера не отменяет чтение: остаётся HTTP-текст с
  `render_fallback` в метаданных.
- Требование окружения: пакет `playwright` (runtime) и браузер
  (`make playwright-install`). Без Chromium `PlaywrightPublicWeb` отдаёт
  `SourceUnavailableError`.

## 1. `BaseAppConfig`

- Абстрактный наследник `BaseSettings` с обязательным `check_invariants()`,
  который вызывается в `@model_validator(mode='after')`; опечатка в ключе TOML
  или в секции — ошибка старта, а не молчаливый дефолт.
- Приоритет источников (аргументы → env → dotenv стенда → профильный и базовый
  TOML → `secrets_dir`) и правило «файл существует, только если меняет
  поведение» — [config](config.md).
- `load()` кэширует экземпляр на класс; `reload()` сбрасывает; `load(**overrides)`
  кэш не использует.
- `resolve_base_dir()` по умолчанию возвращает корень репозитория (как dotenv),
  поэтому TOML поставки не теряется при запуске из другого cwd; `APP_CONFIG_DIR`
  и `base_dir` класса остаются явным переопределением.
- `from_env_mapping(env, app_env=...)` собирает и валидирует конфиг из снимка
  переменных без чтения процесса/dotenv/TOML: им проверяет production-инварианты
  `PersistenceConfig`/`StorageConfig` preflight. `env.py::resolve_env_value` даёт
  тот же приоритет process → dotenv и расшифровку `enc:` читателям вне конфига.
- **`safe_dump()`:** маркеры секретов (`password`, `secret`, `token`, `api_key`,
  `dsn`) сравниваются с **целыми сегментами** имени ключа, поэтому `max_tokens`
  не маскируется; остальное рекурсивно проходит через `mask_data()`.
- `ConfigSection` — `frozen=True`, `extra='forbid'`, `validate_default=True`.
- `PhoenixTracingConfig` использует `extra='ignore'`: системные `PHOENIX_PORT` и
  `PHOENIX_CLIENT_HEADERS` не ломают валидацию.

## 2. Логирование

- Единый логгер `sisyphus`; дочерние — `sisyphus.<module>`.
- В `debug_profiles` (`local`) — текст и `DEBUG`; в `test`/`prod` — JSON
  (`JsonFormatter`) и `INFO`. В `prod` запрещены `mask=False` и `format='text'`.
- JSON-запись содержит поле `env` (профиль запуска): один и тот же ключ во всех
  процессах, чтобы UI/worker/memory-worker различались при сборке логов.
- Уровни: `DEBUG` — отладка (вход/выход, параметры без PII, `rowcount`,
  длительности); `INFO` — только ключевые бизнес-события; `WARNING` —
  ожидаемый отказ (ACL, TTL, чужой lock); `ERROR` — ошибка с сохранённым
  happy-path (fallback сработал); `FATAL` — сценарий нельзя продолжить.
  Одно событие пишет один слой: store/UI — технические поля, бизнес-уровень —
  граница, где известен `user_id`.
- На `StreamHandler` навешиваются `ProfileFilter` и `MaskingFilter`.
  `MaskingFilter` работает fail-closed: при сбое правил запись заменяется
  маркером `<MASKING_FAILED>`, а сигнал уходит в `sys.__stderr__`.
  Корреляционные ключи и маскирование metadata/extra задаёт общий контракт
  `logging/correlation.py`: его же используют `trace_context` и
  `MaskingSpanExporter`, поэтому `run_id`/`session_id` не превращаются в
  `<SECRET>`, а PII/секреты в значениях маскируются.
- **Второй namespace `src.*`:** слои, которым запрещено импортировать
  `infrastructure` (`application`), и UI-адаптер пишут через
  `logging.getLogger(__name__)`. `setup_logging()` подключает namespace `src`
  к тому же обработчику (`_attach_source_namespaces`), иначе записи уходили бы
  в root без маскирования.
- Если root ещё не настроен, `setup_logging()` ставит на него обработчик с
  `MaskingFilter` для `WARNING+`: логи сторонних библиотек не должны обходить
  маскирование. Уже настроенный снаружи root не переопределяется.
- `ContextLogger` — `logging.LoggerAdapter`, добавляющий постоянные поля к каждой
  записи и поддерживающий `.fatal()`; контекст задаётся `get_logger(module,
  **context)`/`bind()` и дополняется task-local `log_context`.
- `src/infrastructure/logging/trace_ids.py` — единый helper извлечения
  `trace_id`/`span_id`/`traceparent` (OTel с fallback OpenInference/LangChain);
  его используют `ProfileFilter`, `MaskingFilter` и `agent_tracing.context`.
- Шумные логгеры настраиваются через `LOG_*` (дефолты в `LoggingConfig`),
  OTLP-экспортёра — в `config/tracing.toml`. `LoggingConfig` и `MaskingConfig`
  не имеют TOML-файла в поставке: их значения задают `LOG_*`/`MASK_*` и дефолты
  классов. `SpeechConfig` и `ReflexSettings` объявляют `config_files = ()`.

## 3. Маскирование

`Masker.mask()` делает три прохода:

1. `key=value` рядом с секретными именами ключей (`sensitive_key_pattern`);
2. контекстные номера документов/счетов после меток (`document_label_pattern`:
   ИНН, СНИЛС, паспорт, карта, IBAN и др.);
3. единая альтернация `PLACEHOLDER_RULE`, `SECRET_RULES`, `PII_RULES` и
   опционально `STRICT_RULES` (валидация карт алгоритмом Луна).

`Masker.mask_mapping()` якорит regex имени ключа с обеих сторон
(`rf'^(?:{pattern})$'`), чтобы `max_tokens` не попадал под `tokens?`.
`get_masker()` импортирует `MaskingConfig` лениво (разрыв цикла с `app_config`);
исходные секреты не кэшируются.

Маскирование спанов Phoenix: публично остаются `MaskingSpanExporter`,
`attach_masking_exporter` и `mask_readable_span`; экспортёр маскирует атрибуты,
события, ссылки, статус и resource attributes. Ошибка обёртки/подключения
экспортёра fail-closed: провайдер закрывается, трейсинг отключается (при
`required=true` — ошибка старта), а не отправляет немаскированные спаны.
Legacy `MaskingSpanProcessor`/`attach_masking_processor`/`mask_span_in_place`
удалены из runtime и публичного API.

## 4. HTTP-клиенты

```text
http/
├── settings.py      # HttpConfig (env HTTP_), RETRY_EXCEPTIONS
└── http_factory.py  # retrying/single-shot/guarded фабрики AsyncClient/Client
```

- Корневые настройки: `timeout=10.0`, `attempts=3`, `backoff_factor=0.5`,
  `jitter_factor=0.2` (`0..1`, проверяется при `load()`), `verify_ssl=True`
  (в prod `false` запрещён), `retry_statuses={429,502,503,504}`, лимиты
  публичного документа (`max_response_bytes`, `allowed_mime_types`,
  `user_agent`). Отдельного поля `client.verify_ssl` нет: проверка TLS задаётся
  только общим `HttpConfig.verify_ssl` (дефолт `True`) и передаётся во все
  httpx-клиенты.
- Три режима фабрики: `retrying` (`create_async_http_factory`,
  `create_http_factory`, `make_retrying_*_client`) — общий пул
  (`limits` уходит в `AsyncHTTPTransport`/`HTTPTransport`), ретраи по
  статусам/исключениям, явные `allowed_methods`/`extra_retry_statuses` и
  `trust_env=False` по умолчанию; `single_shot` (`create_single_shot_*_client`)
  — ровно один запрос без `RetryTransport`; `guarded` (`create_guarded_*`) —
  `single_shot` с `follow_redirects=False` и `trust_env=False` для
  SSRF-guard клиентов. Все режимы принимают `verify`/CA, `headers`/UA,
  `limits`, `transport` для тестов и явный `trust_env`.
- `attempts` — общее число попыток (включая первую), поэтому в `Retry` уходит
  `total=attempts-1` (SDK считает только ретраи). Явные пустые
  `retry_statuses`/`retry_exceptions` отключают соответствующие повторы:
  пустой `status_forcelist` не подменяется дефолтом SDK, в том числе при
  `increment/copy_with`.
- Секция `[limits]`: `max_connections=100`, `max_keepalive_connections=20`,
  `keepalive_expiry=30.0`. Поиск (`search/http_client.py`) строит клиент Exa
  через `create_async_http_factory` поверх того же `HttpConfig`
  (`allowed_methods=('POST',)`, статусы конфига плюс `500`, `total=attempts-1`);
  ddgs берёт оттуда же таймаут/попытки/backoff/джиттер.
- Каталог моделей, probe пользовательского провайдера (guarded/single-shot),
  GitHub Issues (HTTPS-инвариант, `single_shot`, константы API version/UA),
  аннотации Phoenix (single-shot с CA, fail-open), capability-скаутинг и
  `HttpPublicWeb` используют ту же фабрику. Прямое создание
  `httpx.AsyncClient`/`httpx.Client`/`RetryTransport` вне `http_factory.py`
  (и обоснованных benchmark-утилит `devtools/bench`) запрещает
  `tests/contract/test_http_clients_contract.py`.
- Объём результата общий для прямого и браузерного транспорта: `http/limits.py`
  (`MAX_TEXT_CHARS` 20 000, `MAX_REDIRECTS` 5, `FIRST_ERROR_STATUS` 400).
  Провайдеры поиска делят `search/limits.py` (заголовок 300, сниппет 600) и
  `application/search/limits.py` (домены/запрос/выдача): иначе длина контекста
  зависела бы от выбранного движка.
- `RETRY_EXCEPTIONS` остаётся в коде: это типы Python (`TimeoutException`,
  `ConnectError`, `httpx.NetworkError`, `socket.gaierror`, `OSError`).
- Инварианты: `max_keepalive_connections <= max_connections`, статусы в
  `400..599`, непустой allowlist MIME, в `prod` обязателен `verify_ssl=True`.
- MCP-транспорт (`src/infrastructure/mcp/client.py::_ServerWorker`) перед
  созданием streamable HTTP клиента проверяет URL и DNS резолв общим
  `UrlGuard.validate` + `ensure_public_host` для discovery, админских и
  пользовательских серверов; `extra_allowed_hosts` пробрасывается как исключение
  только для тестов/локального стенда. Типизированные ошибки SDK сводятся к
  `MCPCallError`/`MCPTimeoutError`, чтобы внешний слой различал отказ сервера,
  интерактивный ввод и транспортный сбой.

`models.check_provider()` и `agent_tracing.collector.check_collector()`
используют `attempts=1`: диагностика должна отвечать быстро и не маскировать
недоступность ретраями. Генерация LLM через эту фабрику **не** идёт — у SDK
свои клиенты и `ModelRetryMiddleware`.

## 5. Event loop (`runtime.py`)

- `RecoveringSelectorEventLoop` — наследник `SelectorEventLoop` для Windows:
  при EOF или `ConnectionResetError`/`OSError` на self-pipe закрывает старую
  связку, создаёт и регистрирует новую, пишет безопасный `WARNING` с `reason`,
  `error_type` и `count` (без сырого OS-текста) и продолжает обработку.
  Обычный `call_soon_threadsafe` после восстановления снова будит цикл.
  Без этого Windows `SelectorEventLoop` после сетевого сброса бесконечно
  читал EOF/ошибку на каждой итерации, забивая CPU и лог.
- `create_selector_loop()` отдаёт `RecoveringSelectorEventLoop` на Windows и
  обычный `SelectorEventLoop` на остальных платформах; его используют
  `run_compatible()` и фабрика Uvicorn в `src/ui_reflex/runtime/loop.py`.
  `run_compatible()` на не-Windows оставляет фабрику по умолчанию (Unix-loop с
  сигналами), а политику процесса не меняет.
- Браузерный рендер не запускает Playwright в основном селекторном цикле:
  `PlaywrightPublicWeb` поднимает ленивый выделенный поток с Proactor-loop на
  Windows (на остальных — selector-loop), держит там `_shared`, семафор слотов,
  `AsyncExitStack` и lock браузера, а `aclose()` закрывает связку и
  останавливает/дожидается поток. `RenderedPublicWeb.aclose()` делегирует
  закрытие браузерному адаптеру, а `AppContainer.aclose()` закрывает
  собранный публичный веб при остановке процесса.

## Тесты

`tests/unit/infrastructure/` (`test_configs_and_masking.py`, `test_logging.py`,
`test_db_inventory.py`, `test_rendered_web.py`, `test_rendered_web_reuse.py`,
`test_observability_config.py`, `test_observability_backends.py`,
`test_observability_feedback.py`), `tests/unit/test_runtime_event_loop.py`,
`tests/unit/test_production_preflight.py`, `tests/unit/test_dev_stack.py`.
