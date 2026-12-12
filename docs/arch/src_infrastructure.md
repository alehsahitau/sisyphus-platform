# src/infrastructure — config, logging, masking, http

Технический фундамент и адаптеры. Пакеты `utils` в проекте **ликвидированы**:
новые модули создаются только в профильных пакетах.

```text
src/infrastructure/
├── config/
│   ├── app_config.py   # BaseAppConfig, ConfigSection, Environment, detect_profile
│   ├── env.py          # load_env_file() для entrypoint'ов
│   ├── runs.py         # RunExecutionConfig (режим inprocess/worker, lease, TTL)
│   ├── ui.py           # UiConfig (SISYPHUS_UI_, config/ui.toml): тема, токены, геометрия, размеры
│   ├── i18n.py         # I18nConfig (config/i18n/*.toml): каталоги RU/EN, без env и профилей
│   ├── registration.py # политика публичной регистрации (non-prod on, prod двумя флагами)
│   ├── features.py     # FeatureConfig (FEATURES_): tri-state off/soon/on
│   ├── memory.py       # MemoryConfig (MEMORY_): флаги чтения/записи и кандидатов
│   ├── notifications.py # NotificationsConfig (NOTIFICATIONS_): выключатель и размер страницы
│   ├── retention.py    # подписи сроков хранения для «Настроек» (метки db/catalog.toml)
│   ├── secrets.py      # шифрование секретов enc: в env-файлах (Fernet + APPLICATION_KEY)
│   ├── storage.py      # StorageConfig (STORAGE_): backend postgres/s3, TTL байтов, креды S3
│   └── reflex.py       # ReflexSettings (SISYPHUS_REFLEX_): follower, history
├── storage/
│   └── object_store_s3.py # S3ObjectStore: path-style boto3, идемпотентные delete/exists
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
├── parsers/            # DeterministicResumeExtractor (.txt/.docx/.pdf)
├── mcp/                # MCP-клиент, discovery, сессионные ключи
├── agent_runtime/      # executor, projection, stream_helpers, budget, status
├── security/           # InMemoryLoginThrottle: лимит попыток входа (окно + блокировка)
├── mail/               # доставка reset-ссылок: dev inline / production mail_not_configured
├── persistence/        # PostgreSQL-адаптеры app.* и LangGraph-схемы
└── runtime.py          # run_compatible(): SelectorEventLoop/Runner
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
- `HttpPublicWeb` — httpx, ручные redirect'ы, лимит 2 МБ / 20k символов,
  `trust_env=False`, без cookies. Метаданные помечают `render_engine='http'`.
- `PlaywrightPublicWeb` — headless Chromium: навигация и чтение, **без кликов и
  ввода**. Тот же гард применяется к каждому запросу страницы (включая
  субресурсы и redirect'ы), разрешены только `GET`/`HEAD`/`OPTIONS`; `POST` и
  другие изменяющие методы обрываются. Контекст одноразовый и без профиля. Возвращает
  `page_signals` (`closed`, `closed_markers`, `apply_available`) — эвристику по
  тексту, а не подтверждённый факт о странице.
- `RenderedPublicWeb` — HTTP-first: браузер включается только когда HTTP-текст
  короче `[browser].min_text_chars`, то есть страница почти наверняка
  клиентская. Сбой браузера не отменяет чтение: остаётся HTTP-текст с
  `render_fallback` в метаданных.
- Требование окружения: пакет `playwright` (runtime) и браузер
  (`make playwright-install`). Без Chromium `PlaywrightPublicWeb` отдаёт
  `SourceUnavailableError`, а PDF собирается reportlab-фолбэком.

## 1. `BaseAppConfig`

- Абстрактный наследник `BaseSettings` с обязательным `check_invariants()`,
  который вызывается в `@model_validator(mode='after')`; опечатка в ключе TOML
  или в секции — ошибка старта, а не молчаливый дефолт.
- Приоритет источников (аргументы → env → dotenv стенда → профильный и базовый
  TOML → `secrets_dir`) и правило «файл существует, только если меняет
  поведение» — [config](config.md).
- `load()` кэширует экземпляр на класс; `reload()` сбрасывает; `load(**overrides)`
  кэш не использует.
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
- **Второй namespace `src.*`:** слои, которым запрещено импортировать
  `infrastructure` (`application`), пишут через `logging.getLogger(__name__)`.
  `setup_logging()` подключает namespace `src` к тому же обработчику
  (`_attach_source_namespace`), иначе записи уходили бы в root без маскирования.
- Если root ещё не настроен, `setup_logging()` ставит на него обработчик с
  `MaskingFilter` для `WARNING+`: логи сторонних библиотек не должны обходить
  маскирование. Уже настроенный снаружи root не переопределяется.
- `ContextLogger` привязывает `request_id`, `session_id`, `agent` к каждой записи.
- Шумные логгеры настраиваются через `LOG_*` (дефолты в `LoggingConfig`),
  OTLP-экспортёра — в `config/tracing.toml`.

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

## 4. Экспорт документов

```text
export/
├── html_sanitizer.py  # allowlist тегов, удаление всех атрибутов, отказ по размеру
├── html_template.py   # серверная оболочка @page + шаблон секций
├── browser_pdf.py     # Chromium: PDF и один PNG-постер, сеть и JS выключены
└── documents.py       # DocumentRenderer: DOCX/HTML/PDF/PNG и reportlab-фолбэк
```

- `sanitize_resume_html()` оставляет только структурные теги, вырезает
  `script`/`style`/фреймы/медиа/формы вместе с содержимым и снимает **все**
  атрибуты. Неизвестный тег удаляется, текст сохраняется. Предел размера
  (`MAX_VARIANT_HTML_CHARS`) считается по сырому входу — гигантская разметка не
  доходит до парсера; минимум (`MIN_RESUME_HTML_CHARS`) — по очищенному
  документу, поэтому вырезанные блоки не делают фрагмент документа.
- `render_variant_document()` перед рендером повторно санитизирует сохранённую
  разметку и сверяет `html_meta['sha256']`; расхождение — `InvalidCommandError`,
  файл не формируется.
- `BrowserPdfRenderer` создаёт контекст с `java_script_enabled=False`, обрывает
  все запросы маршрутизатором (`data:`/`about:`/`blob:` разрешены) и закрывает
  страницу и контекст в `finally` через `asyncio.wait_for`: зависший `close`
  ограничен `_CLOSE_TIMEOUT_S` и логируется как `WARNING` с `error_type`, а не
  держит слот семафора. `wait_until='domcontentloaded'`, потому что при
  заблокированных запросах `load` может не наступить.
- Нет Chromium: PDF из HTML и PNG — `ExportUnavailableError`; reportlab-фолбэк
  остаётся только для секционного режима и не подменяет HTML-документ.

## 5. HTTP-клиенты

```text
http/
├── settings.py      # HttpConfig (env HTTP_), RETRY_EXCEPTIONS
└── http_factory.py  # create_async_http_factory(), create_http_factory(), make_retrying_*_client()
```

- Корневые настройки: `timeout=10.0`, `attempts=3`, `backoff_factor=0.5`,
  `jitter_factor=0.2`, `verify_ssl` (`false` в local, `true` в prod),
  `retry_statuses={429,502,503,504}`.
- Секция `[limits]`: `max_connections=100`, `max_keepalive_connections=20`,
  `keepalive_expiry=30.0`.
- Объём результата общий для прямого и браузерного транспорта: `http/limits.py`
  (`MAX_TEXT_CHARS` 20 000, `MAX_REDIRECTS` 5, `FIRST_ERROR_STATUS` 400).
  Провайдеры поиска делят `search/limits.py` (заголовок 300, сниппет 600):
  иначе длина контекста зависела бы от выбранного движка.
- `RETRY_EXCEPTIONS` остаётся в коде: это типы Python (`TimeoutException`,
  `ConnectError`, `httpx.NetworkError`, `socket.gaierror`, `OSError`).
- Инварианты: `max_keepalive_connections <= max_connections`, статусы в
  `400..599`, в `prod` обязательны оба `verify_ssl=True`.

`models.check_provider()` и `agent_tracing.collector.check_collector()`
используют `attempts=1`: диагностика должна отвечать быстро и не маскировать
недоступность ретраями. Генерация LLM через эту фабрику **не** идёт — у SDK
свои клиенты и `ModelRetryMiddleware`.

## Тесты

`tests/unit/infrastructure/` (`test_configs_and_masking.py`, `test_logging.py`,
`test_db_inventory.py`), `tests/unit/test_runtime_event_loop.py`.
