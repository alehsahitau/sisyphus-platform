# config/ — файлы конфигурации и инварианты

Все настраиваемые параметры инфраструктуры и агентного ядра вынесены из `.py`-кода в типизированные классы на базе `BaseAppConfig` (`src/infrastructure/config/app_config.py`). Каждый слой имеет свой класс, а файл `config/<name>.toml` существует, только если он **меняет поведение**: значение отличается от дефолта класса, файл несёт данные поставки (тексты, тема UI, каталоги i18n) или задаёт профильную политику оверлея. Файл, все ключи которого повторяют дефолты, удаляется: ключ в TOML сильнее модели, поэтому дубль «замораживает» значение и молча отменяет будущую правку кода. Профильный оверлей подхватывается автоматически (`config/<name>.prod.toml` перекрывает `config/<name>.toml` при `APP_ENV=prod`), если файл существует.

| Класс настроек | Модуль | Файл в каталоге | Префикс env |
|---|---|---|---|
| `HttpConfig` | `src/infrastructure/http/settings.py` | — | `HTTP_` |
| `LoggingConfig` | `src/infrastructure/logging/settings.py` | нет — дефолты класса | `LOG_` |
| `MaskingConfig` | `src/infrastructure/masking/settings.py` | нет — дефолты и правила `masking/rules.py` | `MASK_` |
| `PhoenixTracingConfig` | `src/agent_core/agent_tracing/settings.py` | `config/tracing.toml` + `tracing.local.toml` + `tracing.prod.toml` | `PHOENIX_` |
| `ObservabilityConfig` | `src/infrastructure/config/observability.py` | нет — только env и дефолты класса | `OBSERVABILITY_` |
| `AgentRuntimeConfig` | `src/agent_core/agents/settings.py` | `config/agents.toml` | `AGENT_` |
| `HarnessConfig` | `src/agent_core/harness/settings.py` | `config/harness.toml` | `HARNESS_` |
| `LLMConfig` | `src/agent_core/models/settings.py` | `config/llm.toml` (`[pricing]` — тарифы, `[models.*]` — аргументы генерации, `[capabilities.*]` — reasoning) | `LLM_` |
| `PersistenceConfig` | `src/agent_core/persistence/settings.py` | `config/persistence.prod.toml` (базы нет — дефолты класса) | `PERSISTENCE_` |
| `FileMemoryConfig` | `src/infrastructure/config/file_memory.py` | нет — дефолты класса (`enabled=false`) | `FILE_MEMORY_` |
| `InjectionScannerConfig` | `src/infrastructure/config/injection_scanner.py` | нет — дефолты класса (`decision_model_enabled=false`) | `INJECTION_SCANNER_` |
| `NotificationsConfig` | `src/infrastructure/config/notifications.py` | нет — дефолты класса | `NOTIFICATIONS_` |
| `ListenNotifyConfig` | `src/infrastructure/config/listen_notify.py` | нет — дефолты класса (`enabled=false`) | `LISTEN_NOTIFY_` |
| `ScreeningConfig` | `src/infrastructure/config/screening.py` | нет — дефолты класса (выключен) | `SCREENING_` |
| `DecisionModelsConfig` | `src/infrastructure/config/decision_models.py` | нет — дефолты класса (выключен) | `DECISION_MODELS_` |
| `SpendLimitsConfig` | `src/infrastructure/config/spend_limits.py` | нет — дефолты класса (enforcement не реализован) | `SPEND_LIMITS_` |
| `SubagentTasksConfig` | `src/infrastructure/config/subagent_tasks.py` | нет — дефолты класса (`enabled=false`) | `SUBAGENT_TASKS_` |
| `FeatureConfig` | `src/infrastructure/config/features.py` | `config/features.toml` (поддержка включена) | `FEATURES_` |
| `MCPConfig` | `src/agent_core/mcp/settings.py` | нет — дефолты класса, примеры серверов в [src_agent_core_mcp](./src_agent_core_mcp.md) | `MCP_` |
| `SearchConfig` | `src/infrastructure/search/settings.py` | нет — дефолты класса | `SEARCH_` |
| `SpeechConfig` | `src/infrastructure/config/speech.py` | нет — дефолты класса (`small`/`int8`/CPU) | `SPEECH_` |
| `SecretsVaultConfig` | `src/infrastructure/config/secrets_vault.py` | нет — дефолты класса, KEK из окружения | `SECRETS_VAULT_` |
| `SandboxConfig` | `src/infrastructure/sandbox/settings.py` | нет — выключен по умолчанию, в `prod` запрещён | `SANDBOX_` |
| `SupportConfig` | `src/infrastructure/config/support.py` | `config/support.toml` (GitHub-обращения включены) | `SUPPORT_` |
| `StorageConfig` | `src/infrastructure/config/storage.py` | нет — значения из окружения; в `prod` обязателен `s3` | `STORAGE_` |
| `RunExecutionConfig` | `src/infrastructure/config/runs.py` | нет — только окружение (`dataclass`, не `BaseAppConfig`) | `SISYPHUS_*` (worker/run) |
| `UiConfig` | `src/infrastructure/config/ui.py` | `config/ui.toml` (данные поставки) | `SISYPHUS_UI_` |
| `I18nConfig` | `src/infrastructure/config/i18n.py` | `config/i18n/{ru,en}.toml` (данные поставки) | нет (тексты не зависят от стенда) |
| `ReflexSettings` | `src/infrastructure/config/reflex.py` | нет — дефолты класса | `SISYPHUS_REFLEX_` |
| `ApiSettings` | `src/infrastructure/config/api.py` | нет — только env и дефолты (лимит `/api/v1`) | `SISYPHUS_API_` |
| `RuntimeEnvConfig` | `src/infrastructure/config/runtime_env.py` | нет — только env и дефолты (bootstrap, cookie, recheck токена, PDF-шрифт, версия) | `SISYPHUS_` |

`RuntimeEnvConfig` — `BaseAppConfig` с `config_files = ()`: это граница запуска,
а не поведение подсистемы. Поля читают прежние имена (`SISYPHUS_BOOTSTRAP_*`,
`SISYPHUS_SESSION_COOKIE_SECURE`, `SISYPHUS_API_TOKEN_RECHECK_SECONDS`,
`SISYPHUS_PDF_FONT_PATH`, `SISYPHUS_VERSION`) и расшифровывают `enc:`-секреты
(например, bootstrap-пароль); дефолты окна токена и bootstrap не дублируются в
коде и preflight.

`RunExecutionConfig` — `frozen dataclass` на `os.getenv`, а не `BaseAppConfig`:
он не участвует в TOML-каталоге и в общем приоритете источников, поэтому в
`tests/contract/test_config_files.py` его нет среди классов `_CLASSES`.
Контракт каталога проверяет каждый лист TOML отдельно (`_LEAF_DEFAULT_EXCEPTIONS`
для явных исключений), а не файл целиком: частичный дубль дефолта так же
замораживает значение.

`ObservabilityConfig` — нейтральный выбор backend'а наблюдаемости
(`phoenix`/`langfuse`/`mlflow`/`opik`) с типизированными секциями. Файла
`config/observability.toml` нет намеренно: значения приходят из env и дефолтов
класса, а секции читают только явные `OBSERVABILITY_<BACKEND>__*` и не
подхватывают vendor-переменные (`LANGFUSE_HOST`, `MLFLOW_TRACKING_URI`,
`OPIK_API_KEY` и т.п.) автоматически. Пока в источниках нет ни одного
`OBSERVABILITY_*`, `config_resolution` переводит совместимый `PhoenixTracingConfig`
(старые `PHOENIX_*`, `config/tracing.toml`, профильные оверлеи) в Phoenix-секцию;
явный `OBSERVABILITY_*` всегда сильнее legacy, а ошибка в нём не откатывается к
Phoenix. Устройство адаптеров и жизненный цикл —
[src_infrastructure_observability](./src_infrastructure_observability.md).

`ApiSettings` — `BaseAppConfig`, но `config_files = ()`: файла `config/api.toml`
нет намеренно, потому что все значения — дефолты класса, а файл из одних дефолтов
замораживает их и валит `test_no_config_file_repeats_only_defaults`. Стенд правит
лимит через `SISYPHUS_API_RATE_LIMIT__ENABLED`,
`SISYPHUS_API_RATE_LIMIT__REQUESTS`,
`SISYPHUS_API_RATE_LIMIT__WINDOW_SECONDS`,
`SISYPHUS_API_RATE_LIMIT__MAX_TRACKED_USERS` (старт `1200/60` — не продуктовый
контракт, а покрытие polling CLI). Окно перепроверки Bearer-токена задаёт
`SISYPHUS_API_TOKEN_RECHECK_SECONDS` (`RuntimeEnvConfig`, дефолт совпадает с
`SESSION_RECHECK_SECONDS` = `5`): в нём проверка считается подтверждённой без
обращения к БД, поэтому это же окно — гарантия задержки отзыва.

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
(`SCREENING_TASKS__<TASK>__ENABLED=true`, `SCREENING_TASKS__<TASK>__ACCEPT_THRESHOLD`);
назначение, режимы и фазы — [screening](./screening.md).

`DecisionModelsConfig` — выключенный по умолчанию слой decision models
(`TypeSafeClassifier`, `OpenAIClassifier`, `GoogleGenAIClassifier`) для
маршрутизации моделей, auto-mode allowlist, CognitiveGearshift и независимых
подфлагов `steer_triage_enabled`, `gearshift_enabled`, `autonomy_enabled`,
`fork_advisor_enabled`, `speculative_fork_enabled`, `skill_automode_enabled`,
`skill_automode_max_risk`, `skill_automode_allow_create`,
`steer_triage_side_branch_min_confidence` (порог `0.5..1.0`, дефолт `0.8`),
`steer_triage_max_side_branch_per_run` (лимит pending-предложений `1..10`,
дефолт `3`), параметров gearshift: `gearshift_route_{low,standard,high}` (id
маршрута из `routes`), `gearshift_effort_{low,standard,high}` (пусто или общий
allowlist reasoning), пороги сложности `gearshift_low_threshold`/`high_threshold`
(`0..2`, `low < high`), `gearshift_classify_every_calls` (`1..20`),
`gearshift_min_dwell_calls` (`0..20`), `gearshift_max_shifts_per_run` (`0..20`) и
`gearshift_breaker_repeats` (`1..10`), а также порогов AdaptiveAutonomy:
`autonomy_high_min_confidence` (дефолт `0.9`) и
`autonomy_unattended_min_confidence` (дефолт `0.75`), оба в диапазоне
`0.5..1.0`. SmartSteerTriage при уверенном `side_branch` только создаёт
pending-карточку ветки, а при любом сбое, выключенном флаге или низкой
уверенности возвращает сообщение в обычную очередь (`additive_hint`);
CognitiveGearshift при auto-выборе резолвит начальную передачу на приёме и
переключает модель/effort в middleware, а при любом сбое откатывается на
baseline. AdaptiveAutonomy при `autonomy_enabled` и режиме пользователя
`high`/`unattended` может авто-разрешить не-P0 действие через классификатор
(P0 всегда остаётся человеку; при выключенном флаге/`manual` классификатор не
вызывается). Файла `config/decision_models.toml` нет намеренно: все значения —
дефолты класса и приходят из `DECISION_MODELS_*`. Мастер-флаг
`DECISION_MODELS_ENABLED`; при `enabled=false` классификатор не вызывается
(ноль вызовов), все подфлаги требуют его, а `speculative_fork_enabled`
дополнительно требует `fork_advisor_enabled`. Локальный Jev из llama.cpp
подключается через `backend=typesafe` и loopback `base_url`, внешний endpoint —
только HTTPS с ключом. Маршруты задаются вложенной секцией
(`DECISION_MODELS_ROUTES__FAST__PROVIDER=ollama`); при некорректной конфигурации
слой выключается с `WARNING`, не роняя старт.

`SecretsVaultConfig` — параметры Secret Vault (`SECRETS_VAULT_*`): провайдер KEK
(`provider`, сейчас только `env`), версия KEK по умолчанию
(`active_kek_version`, положительная) и политика `require_kek_in_prod=true`.
Файла `config/secrets_vault.toml` нет намеренно: ключи и активная версия —
граница запуска и секреты, а не поставка. Сами ключи лежат в окружении:
`SISYPHUS_SECRETS_KEK_V<N>` (например `SISYPHUS_SECRETS_KEK_V1`) — base64
32 байта (допускаются 64 hex-символа), активная версия —
`SISYPHUS_SECRETS_KEK_ACTIVE` (сильнее поля конфигурации). Интерфейс внешнего
KMS — протокол `KekProvider` (`src/infrastructure/security/secrets_vault.py`);
заглушка `KmsKekProvider` сетевых вызовов не делает. В `prod` при
`require_kek_in_prod=true` граница запуска (`AppContainer.ensure_runtime_ready`
через `validate_active_kek()`) fail-closed: без валидного активного KEK процесс
пишет `FATAL` и завершается `SecretsVaultUnavailableError`/`EXIT_UNAVAILABLE`;
ошибки не содержат значение ключа. В `local`/`test` старт без KEK разрешён, но
операции сохранения и разрешения секретов отказывают типизированной ошибкой.

`SpendLimitsConfig` — каркас собственных spend-лимитов (`SPEND_LIMITS_`):
`max_cost_per_user_per_day_usd` и `max_cost_per_run_usd` (USD, > 0),
`currency='USD'`, `source='provider_api'`. Enforcement не реализован:
`enforcement_enabled=true` отвергается инвариантом, а `evaluate_spend_limit`
всегда возвращает `enforced=false, allowed=true, reason='not_implemented'`;
лимиты остаются декларацией и не блокируют вызовы. Файла
`config/spend_limits.toml` нет намеренно: все значения — дефолты класса.
`GetUserSpendSummaryQuery` передаёт эти суммы в сводку как `declared_limits` с
`limits_enforced=false`.

`InjectionScannerConfig` — параметры второго, необязательного контура
Pre-Injection Scanner (`INJECTION_SCANNER_*`). Детерминированный сканер
(`src/domain/security/injection_scanner.py`) работает всегда и от флагов не
зависит; второй контур выключен по умолчанию (`decision_model_enabled=false`) и
при выключенном флаге не делает ни одного вызова модели. Файла
`config/injection_scanner.toml` нет намеренно: все значения — дефолты класса.
Правила, вердикты и точки перехвата — [security](./security.md).

`FileMemoryConfig` — файловая память, пользовательские скиллы и куратор
(`FILE_MEMORY_*`). Файла `config/file_memory.toml` нет намеренно: значения —
дефолты класса и окружение стенда. Мастер-флаг `FILE_MEMORY_ENABLED=false`;
эффективные `curator_active`/`user_skills_active`/`product_memory_active` ложны
при выключенном мастере, а декларации `curator_enabled`/`user_skills_enabled`/
`product_memory_enabled`/`skill_curator_enabled` ошибкой не считаются. Лимиты
ревизий/файла/ядра/inbox, расписание и лимиты куратора скиллов/предложений
положительны (`Field` + `check_invariants`); назначение и
контракты — [src_application_memory](./src_application_memory.md) и
[src_infrastructure_storage](./src_infrastructure_storage.md).

Отсутствующий файл — не ошибка: значения берутся из дефолта класса, env или
dotenv-файлов стенда (`environment/`). Файл нужен, когда значение надо
зафиксировать в поставке или менять без правки кода. Полный список файлов и сами дубли контролирует
`tests/contract/test_config_files.py`.

## Профильные оверлеи

Оверлей существует, только если он меняет политику, а не повторяет дефолт
класса. Сейчас их три:

| Файл | Что меняет | Почему не дефолт |
|---|---|---|
| `config/persistence.prod.toml` | `auto_setup = false` | локально схему удобно поднимать самим, в production её меняет release-job |
| `config/tracing.local.toml` | `capture_content = true`, `mask_spans = false` | только локальная отладка: спаны Phoenix содержат промпты, ответы и PII; test/prod остаются с безопасным базовым профилем `capture_content=false`, `mask_spans=true` |
| `config/tracing.prod.toml` | `required = true` | локально коллектор может быть выключен, в production его недоступность — отказ старта |

In-memory fallback удалён из рантайма и конфигурации: отдельного флага больше
нет, недоступная БД в bootstrap всегда даёт `PersistenceUnavailableError`.
`create_in_memory_persistence()` остаётся явным тестовым helper'ом; «успешный»
ответ в памяти теряется при рестарте и не является продуктовым путём. Каталог и
дубли контролирует contract-тест: добавил файл — либо он отличается от дефолта,
либо объясни причину исключения.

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
| `HttpConfig` | `max_keepalive_connections <= max_connections`; `retry_statuses` только в `400..599`; `allowed_mime_types` не пуст; в `prod` обязателен `verify_ssl=True` |
| `LoggingConfig` | Непустой `name`, валидные имена уровней; в `prod` запрещены `mask=False` и `format='text'` (только JSON с маскированием) |
| `MaskingConfig` | `card_min_digits <= card_max_digits`; заглушки строго формата `<[A-Z_]{2,}>` (для идемпотентности `PLACEHOLDER_RULE`); в `prod` запрещены `key_aware=False` и непустой `disabled_tags` |
| `PhoenixTracingConfig` | Валидный `http(s)` URL; `autostart=True` разрешён только для `local_hosts`; в `prod` запрещены `autostart=True`, `batch=False`, `mask_spans=False`, `capture_content=True` и внешний коллектор по `http://`; CA для TLS-прокси разрешается единым resolver (`PHOENIX_CA_CERTIFICATE` → `OTEL_EXPORTER_OTLP_CERTIFICATE`, конфликт/нечитаемость — ошибка); базовый профиль безопасен (`capture_content=false`, `mask_spans=true`), local-debug — `config/tracing.local.toml` |
| `ObservabilityConfig` | Непустой `service_name`; известный уровень логгеров; валидный HTTP(S) endpoint выбранной секции; `phoenix.autostart` только для локального хоста; в `prod` запрещены `batch=False`, `mask_spans=False`, `capture_content=True`, `phoenix.autostart` и внешний `http://` у выбранного backend'а; секции запрещают переопределять приватность |
| `AgentRuntimeConfig` | `capabilities.summarization_keep < capabilities.summarization_trigger`; бюджеты `max_total_tokens`/`max_wall_clock_sec`/`max_cost_usd` > 0; бюджет шагов вычисляется по графу и полу `recursion_limit` |
| `HarnessConfig` | Для секции с `family="qwen3"` (в любой секции провайдера) обязательны `tool_call_format="hermes"` и `forbid_react_stopwords=True`; секция `ollama` допускает любое семейство; для `mistral` — `strict_json_schema=True`; для `codestral` — `supports_tool_calling=False`; `family` остальных секций совпадает с её именем |
| `LLMConfig` | `default_provider` присутствует среди известных профилей; нет конфликта имён `custom` со встроенными; ключи `[models.*]` и `[capabilities.*]` ссылаются на известный провайдер; аргументы поддержаны его видом; `omit` не выходит за managed-набор; `params` не перекрывает типизированные аргументы и SDK-алиасы; `capabilities.default` входит в `levels`; в `prod` активный внешний `ApiProviderProfile` обязан иметь `api_key` |
| `FileMemoryConfig` | Лимиты и интервалы куратора памяти/скиллов, истории, inbox и предложений положительны (`Field` + `check_invariants`); `enabled=false` — мастер-флаг, при этом `curator_enabled`/skills/product/`skill_curator_enabled` остаются декларациями и не ошибка |
| `StorageConfig` | в `prod` обязательны `backend='s3'` и `allow_db_fallback=False`; `backend='s3'` требует endpoint, access key и secret key |
| `UiConfig` | Нативные props темы — только допустимые значения Radix; геометрия/радиусы/размеры шрифта — `CssLength` (число с единицей); трекинг — `LetterSpacing` (`em`-число); тени — `CssShadow` (слои фиксированной формы, без произвольного CSS); `typography.line_height` в `0.8..3`; токены — `"<палитра>.<оттенок 1..12>"`, неизвестное имя токена отклоняется, частичный набор дополняется умолчаниями |
| `I18nConfig` | Ровно локали `SUPPORTED_LOCALES`; ключи и `{placeholders}` совпадают между RU/EN; `errors.*` покрывает все коды `ApplicationError`; пустые и необрезанные значения запрещены; оба TOML-файла обязательны, env и профильные оверлеи отключены |
| `ReflexSettings` | `follow_timeout_seconds > stall_seconds`; `0.05 <= poll_interval_active_seconds <= poll_interval_seconds` (проверяются оба конца: слишком частый опрос и «ускоряющий» интервал, который на деле медленнее базового); `history.page_size` в `1..500` |
| `MCPConfig` | имена серверов уникальны; `default_deny=false` запрещён; `user_connectors_enabled` не зависит от админского `enabled` |
| `ScreeningConfig` | `mode='enforce'` в v1 отвергается; включённая задача требует `enabled=true`; `content_mode='text'` требует `backend='typesafe'`; `typesafe` требует `base_url` со схемой `https` вне loopback-хоста |
| `DecisionModelsConfig` | Все подфлаги (`router_enabled`, `auto_mode_enabled`, `steer_triage_enabled`, `gearshift_enabled`, `autonomy_enabled`, `fork_advisor_enabled`, `speculative_fork_enabled`, `skill_automode_enabled`) требуют `enabled=true`; `speculative_fork_enabled` дополнительно требует `fork_advisor_enabled`; `skill_automode_allow_create` требует `skill_automode_enabled`, `skill_automode_max_risk` в `(0, 0.5]`; `steer_triage_side_branch_min_confidence` в `[0.5, 1.0]`, `steer_triage_max_side_branch_per_run` в `[1, 10]`; `gearshift_route_*` ссылается на существующий маршрут `provider`/`model`, `gearshift_effort_*` пуст или из allowlist reasoning, `gearshift_low_threshold < gearshift_high_threshold` в `0..2`, `classify_every`/`dwell`/`max_shifts`/`breaker_repeats` в границах `Field`; пороги `autonomy_high_min_confidence`/`autonomy_unattended_min_confidence` в `[0.5, 1.0]`; роутер без `routes` или с маршрутом без `provider`/`model` отвергается; `base_url` только `http(s)`, HTTP — лишь для loopback; `typesafe` подставляет `jev-latest` и требует ключ вне loopback; `openai`/`google` требуют модель и ключ |
| `SpendLimitsConfig` | `enforcement_enabled=true` отвергается: enforcement spend-лимитов не реализован; заданные суммы лимитов строго больше 0 |
| `SecretsVaultConfig` | `provider` только `env`; `active_kek_version >= 1`; `SISYPHUS_SECRETS_KEK_ACTIVE` перекрывает поле версии; `require_kek_in_prod=true` — политика fail-closed, `validate_active_kek()` проверяет наличие 32-байтного ключа без раскрытия значения |

## Синхронное делегирование удалено

`AgentCapabilities.general_purpose_subagent`, `subagent_mode`,
`subagent_capabilities`, `subagent_recursion_limit`, `max_subagent_depth`,
`DelegationSection` (`[delegation]`, `AGENT_DELEGATION__*`) и
`[subagent_prompts]` удалены вместе с sync-контуром. `HarnessProfile`
всегда собирается с `general_purpose_subagent.enabled=false`, поэтому
`create_deep_agent` не добавляет скрытый `task`-саб-агент; запускать
фоновые задачи можно только через `capabilities.async_subagents`
(`start_async_task` и остальные четыре инструмента), а ревью действия до
HITL — через `pre_action_review`/`pre_action_reviewers`.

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
`BaseAppConfig`, поэтому процессы не расходятся в том, что читают. Файлы
читаются напрямую через `python-dotenv` (`dotenv_values`), объявленный прямой
зависимостью проекта. Пути якорятся к корню репозитория, а не к текущему
каталогу: TOML по умолчанию тоже читается от корня
(`BaseAppConfig.resolve_base_dir()`), а `APP_CONFIG_DIR` или явный `base_dir`
класса переключают каталог TOML. Запуск worker'а/скрипта из другого cwd не
теряет `config/*.toml` и профильные оверлеи.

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
  ошибка старта с именем переменной/поля; шифротекст не уходит провайдеру как
  ключ. `resolve_env_value(name)` в `env.py` читает process env → dotenv-файлы
  стенда и расшифровывает `enc:` в обеих ветках (включая `enc:` в переменной
  процесса) с тем же именем переменной в ошибке; им пользуются запасной
  `DATABASE_URL`, `SISYPHUS_WORKER_LOCK_DSN` и ops-скрипты.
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
| `SISYPHUS_E2E_DATABASE_URL`, `SISYPHUS_E2E_ADMIN_URL` | изолированная БД E2E: готовый DSN либо административный DSN, по которому runner создаёт/релизит/удаляет `sisyphus_e2e_<pid>_<hex>`; fallback на `DATABASE_URL`/dev запрещён, дочерние UI/worker получают только target DSN |
| `CHECKPOINT_METRICS_DATABASE_URL`, `SCHEMA_PERF_DATABASE_URL`, `DURABILITY_DATABASE_URL`, `PREFLIGHT_DATABASE_URL` | read-only DSN замеров checkpoint, latency планов (`EXPLAIN ANALYZE`), durability и HA/PITR preflight |
| `PHASE4_DATABASE_URL`, `GRAPH_LOAD_DATABASE_URL`, `UPGRADE_SMOKE_DATABASE_URL`, `BACKFILL_DATABASE_URL` | одноразовые БД триггеров фазы 4, нагрузочного графа, проверки апгрейда схемы и backfill исходных файлов в S3 |
| `REPLAY_DELETIONS_DATABASE_URL`, `RESTORE_DRILL_SOURCE_DATABASE_URL`, `RESTORE_DRILL_TARGET_DATABASE_URL`, `SISYPHUS_PG_CLIENT_CONTAINER`, `SISYPHUS_RESTORE_DRILL_NO_PG_CLIENT` | replay реестра удалений и restore drill: source/target — разные БД, клиент `pg_dump` той же мажорной версии; локально при пустом контейнере берётся compose-сервис `db`, `SISYPHUS_RESTORE_DRILL_NO_PG_CLIENT=1` отключает авто-поиск |
| `SISYPHUS_DELETION_LEDGER_DIR`, `SISYPHUS_SKIP_DELETION_REPLAY` | append-only реестр удалений вне окна БД и осознанный пропуск replay после restore |
| `SISYPHUS_BACKUP_RETENTION_DAYS`, `SISYPHUS_BACKUP_MAX_AGE_HOURS`, `SISYPHUS_ARCHIVE_MAX_AGE_SECONDS`, `DURABILITY_MAX_LAG_SECONDS`, `MAX_DEAD_TUPLES`, `DURABILITY_REQUIRE_REPLICA` | сроки хранения копий/архива и пороги durability-проб |
| `PERSISTENCE_AUTO_SETUP`, `PERSISTENCE_POOL__PREPARED_STATEMENTS` | запрет самостоятельного DDL в production и отключение prepared statements для PgBouncer; схема LangGraph зафиксирована (`langgraph`) и не настраивается |
| `SISYPHUS_RUN_EXECUTION_MODE` | `worker` — единственный режим исполнения; `inprocess` — деградация без PostgreSQL, ход отклоняется |
| `SISYPHUS_WORKER_MAX_CONCURRENT_RUNS`, `SISYPHUS_MAX_ACTIVE_RUNS_PER_USER`, `SISYPHUS_WORKER_ALLOW_MULTIPLE` | слоты на процесс (в compose — 10), лимит `running` на пользователя, несколько run-worker'ов на одной БД |
| `SISYPHUS_WORKER_POLL_SECONDS`, `SISYPHUS_WORKER_LEASE_SECONDS`, `SISYPHUS_WORKER_CLAIM_BATCH`, `SISYPHUS_WORKER_DELTA_FLUSH_MS`, `SISYPHUS_WORKER_DRAIN_SECONDS`, `SISYPHUS_WORKER_ID` | ритм опроса, lease и heartbeat, размер claim-пачки, потолок паузы между записями батчированных дельт (мс, `0` — только порог символов), дожитие по SIGTERM, имя владельца запуска |
| `SISYPHUS_APPROVAL_TTL_HOURS`, `SISYPHUS_UNIFIED_TASK_WORKER` | срок жизни HITL-proposal и режим единого run + куратор памяти worker'а |
| `LLM_SERVER_PROVIDER__ENABLED`, `LLM_SERVER_PROVIDER__LABEL`, `LLM_SERVER_PROVIDER__BASE_URL`, `LLM_SERVER_PROVIDER__MODEL`, `LLM_SERVER_PROVIDER__API_KEY`, `LLM_SERVER_PROVIDER__HEADERS`, `LLM_SERVER_PROVIDER__USER_AGENT` | серверный OpenAI-совместимый провайдер: каталог `GET {base_url}/models` наполняет выбор модели в UI; заголовки и `User-Agent` — для шлюзов, требующих id сессии; ключ только в окружении |
| `LLM_DEFAULT_PROVIDER`, `LLM_OLLAMA__MODEL`, `LLM_OLLAMA__BASE_URL`, `LLM_OLLAMA__NUM_CTX`, `LLM_OLLAMA__KEEP_ALIVE`, `LLM_OLLAMA__NUM_PREDICT`, `LLM_OLLAMA__REASONING`, `LLM_MISTRAL__MODEL`, `LLM_MISTRAL__API_KEY`, `LLM_CUSTOM` | выбранный провайдер, ключ внешнего провайдера, JSON кастомных провайдеров; локальная модель Ollama (`LLM_OLLAMA__*`) — закомментированный opt-in пример, а не активный дефолт поставки |
| `LLM_MODELS` | аргументы генерации по моделям одной JSON-переменной (`{"openai:gpt-5.5": {"omit": ["temperature","top_p"]}}`); отдельные поля `[models.*]` задаются только в TOML |
| `LLM_CAPABILITIES` | ручные reasoning-возможности одной JSON-переменной (`{"openai:gpt-5.5": {"supported": true, "levels": ["low","medium","high"]}}`); сильнее live-скаутинга |
| `HARNESS_ENABLED`, `HARNESS_EXCLUDE_EXECUTE_BY_DEFAULT`, `HARNESS_THINK__ENABLED`, `HARNESS_APPLY_RUN_REASONING` | флаги harness-профиля; бюджеты `think` задаются в секции провайдера; `HARNESS_APPLY_RUN_REASONING=false` отключает per-run reasoning middleware |
| `AGENT_MAX_SUBAGENT_DEPTH`, `AGENT_TRACING` | глубина делегирования и включение трейсинга агента |
| `AGENT_CRITICAL_RUBRIC_ENABLED` | opt-in критической rubric-проверки агента; по умолчанию `false` |
| `FEATURES_SUPPORT_ASSISTANT`, `FEATURES_COMPOSER_ATTACH` | `off`/`soon`/`on` для пункта «Помощь»/агента поддержки и скрепки вложений черновика; поставка включает обе фичи `on` в `config/features.toml`, смена действует после рестарта |
| `SUPPORT_GITHUB__ENABLED`, `SUPPORT_GITHUB__REPO`, `SUPPORT_GITHUB__LABELS`, `SUPPORT_GITHUB__API_URL`, `SUPPORT_GITHUB__TIMEOUT_SEC` | публикация обращений: репозиторий `owner/name`, метки, API и таймаут; поставка — `config/support.toml` |
| `SUPPORT_GITHUB__TOKEN` | PAT с правом Issues: write только на репозиторий поддержки; только env/secrets, не TOML и не логи |
| `SEARCH_ENABLED`, `SEARCH_DDG_ENABLED`, `SEARCH_DDG_FALLBACK_BACKEND`, `SEARCH_DDG_WIKIPEDIA_REGION`, `SEARCH_EXA_ENABLED`, `SEARCH_EXA_API_KEY` | политика веб-поиска, резервный движок ddgs, язык Википедии и ключ Exa (допустим алиас `EXA_API_KEY`) |
| `SPEECH_ENABLED`, `SPEECH_MODEL`, `SPEECH_DEVICE`, `SPEECH_COMPUTE_TYPE`, `SPEECH_CPU_THREADS`, `SPEECH_NUM_WORKERS`, `SPEECH_BEAM_SIZE`, `SPEECH_VAD_FILTER`, `SPEECH_LANGUAGE`, `SPEECH_MAX_AUDIO_BYTES`, `SPEECH_MAX_AUDIO_SECONDS` | локальное распознавание речи: модель Whisper и точность CTranslate2, потоки CPU, ширина луча, отсечение тишины, язык записи и пределы аудио |
| `PHOENIX_ENABLED`, `PHOENIX_REQUIRED`, `PHOENIX_AUTOSTART`, `PHOENIX_FEEDBACK_ANNOTATIONS_ENABLED` | выключатель трейсинга, отказ вместо деградации, in-process коллектор для локального стенда; opt-in отправка оценок ответов HUMAN-аннотациями по `trace_id` запуска (по умолчанию `false`, требует `PHOENIX_ENABLED=true`). В prod-like UI перекрывает `PHOENIX_REQUIRED=false` (fail-open, старт без коллектора), worker'ы остаются `required=true` |
| `PHOENIX_COLLECTOR_ENDPOINT`, `PHOENIX_PROJECT_NAME`, `PHOENIX_PROJECT`, `PHOENIX_SERVICE_NAME`, `PHOENIX_GRPC_PORT` | HTTP/REST-база коллектора и отдельный gRPC-порт для protocol=`grpc` (стандартная переменная Phoenix/OTel; переопределяет `default_grpc_port`), проект и `service.name` спанов (`sisyphus-worker`/`sisyphus-memory-worker`/`sisyphus-ui`). Канонический `PHOENIX_PROJECT` имеет приоритет над алиасом `PHOENIX_PROJECT_NAME`, при конфликте — `WARNING`; UI отправляет accept-спан и связывает worker через `traceparent` |
| `PHOENIX_BATCH`, `PHOENIX_BATCH_SCHEDULE_DELAY_MS`, `PHOENIX_PERIODIC_FLUSH_INTERVAL_MS` | пакетный экспорт, период фонового батча и принудительный flush по таймеру |
| `PHOENIX_API_KEY`, `PHOENIX_CA_CERTIFICATE`, `OTEL_EXPORTER_OTLP_CERTIFICATE` | ключ self-hosted инстанса и единый CA TLS-прокси (health-check, экспортёр и preflight): `PHOENIX_CA_CERTIFICATE` приоритетнее; конфликт разных путей и нечитаемый/отсутствующий файл — ошибка |
| `PHOENIX_SQL_DATABASE_URL`, `PHOENIX_ENABLE_AUTH` | хранилище коллектора (отдельная БД/SQLite) и auth; читает compose, не приложение |
| `OBSERVABILITY_ENABLED`, `OBSERVABILITY_BACKEND`, `OBSERVABILITY_REQUIRED`, `OBSERVABILITY_SERVICE_NAME`, `OBSERVABILITY_CAPTURE_CONTENT`, `OBSERVABILITY_MASK_SPANS` | нейтральный выбор backend'а наблюдаемости (`phoenix`/`langfuse`/`mlflow`/`opik`), выключатель, отказ вместо деградации, `service.name` спанов и общая приватность; `OBSERVABILITY_*` сильнее legacy `PHOENIX_*`, а vendor env автоматически не читаются |
| `OBSERVABILITY_PHOENIX__COLLECTOR_ENDPOINT`, `OBSERVABILITY_PHOENIX__PROJECT_NAME`, `OBSERVABILITY_PHOENIX__API_KEY`, `OBSERVABILITY_PHOENIX__CA_CERTIFICATE`, `OBSERVABILITY_PHOENIX__FEEDBACK_ANNOTATIONS_ENABLED`, `OBSERVABILITY_PHOENIX__AUTOSTART` | Phoenix-секция neutral-конфига: endpoint, проект, ключ, CA, opt-in feedback-аннотаций и локальный autostart; старые `PHOENIX_*` совместимы, пока нейтральные ключи не заданы |
| `OBSERVABILITY_LANGFUSE__BASE_URL`, `OBSERVABILITY_LANGFUSE__PROJECT_ID`, `OBSERVABILITY_LANGFUSE__PUBLIC_KEY`, `OBSERVABILITY_LANGFUSE__SECRET_KEY`, `OBSERVABILITY_LANGFUSE__FEEDBACK_ENABLED`, `OBSERVABILITY_LANGFUSE__CA_CERTIFICATE` | Langfuse: OTLP endpoint, project id/public key, secret и явное включение Scores API feedback, CA |
| `OBSERVABILITY_MLFLOW__BASE_URL`, `OBSERVABILITY_MLFLOW__EXPERIMENT_ID`, `OBSERVABILITY_MLFLOW__WORKSPACE`, `OBSERVABILITY_MLFLOW__API_KEY`, `OBSERVABILITY_MLFLOW__CA_CERTIFICATE` | MLflow: OTLP endpoint, experiment id, workspace и API key; feedback capability в этом срезе выключена |
| `OBSERVABILITY_OPIK__BASE_URL`, `OBSERVABILITY_OPIK__API_KEY`, `OBSERVABILITY_OPIK__PROJECT_NAME`, `OBSERVABILITY_OPIK__WORKSPACE`, `OBSERVABILITY_OPIK__CA_CERTIFICATE` | Opik: OTLP endpoint, API key, project и workspace; feedback capability выключена до подтверждения маппинга `trace_id` |
| `SISYPHUS_VERSION` | версия сборки в `service.version` спанов и в поле `env`-логов процесса (build-arg, дефолт `dev`) |
| `SISYPHUS_SESSION_COOKIE_SECURE` | `Secure`/`__Host-` cookie; в prod только `1`, `0` — plain-HTTP стенд |
| `REFLEX_SECRET_KEY` | подпись сессионных cookie Reflex 0.12: один случайный ключ ≥32 байт на все backend-реплики; без него рестарт сбрасывает state вкладок, а реплики отвергают сессии друг друга; реальное значение — только env/секрет-стор, в git заглушка |
| `SISYPHUS_BOOTSTRAP_USERNAME`, `SISYPHUS_BOOTSTRAP_PASSWORD`, `SISYPHUS_BOOTSTRAP_USER_ID`, `SISYPHUS_BOOTSTRAP_ROLE`, `SISYPHUS_BOOTSTRAP_ALLOW_ADMIN` | bootstrap-пользователь для локального стенда (`RuntimeEnvConfig`, дефолты `usr_admin`/`admin`); пароль расшифровывается из `enc:`; в prod запрещён preflight'ом |
| `SISYPHUS_REGISTRATION_ENABLED`, `SISYPHUS_REGISTRATION_ALLOW_PUBLIC` | публичная регистрация: в prod только оба флага вместе |
| `SISYPHUS_BACKEND_HOST`, `SISYPHUS_CORS_ALLOWED_ORIGINS`, `SISYPHUS_UI_LOG_LEVEL`, `SISYPHUS_UI_REBUILD`, `SISYPHUS_E2E_REBUILD` | периметр UI: loopback по умолчанию, порт `8913` зафиксирован единой константой (`DEFAULT_BACKEND_PORT`, env-override нет), явный allowlist origin'ов; уровень логов Uvicorn для `src.ui_reflex.run --prebuilt`; force-пересборка prebuilt-фронтенда (manifest `.web/.sisyphus-ui-build.json`) |
| `SISYPHUS_UI_BRAND__PUBLIC_BASE_URL`, `SISYPHUS_PDF_FONT_PATH` | публичный адрес стенда для canonical/og и TTF с кириллицей для PDF |
| `SISYPHUS_UI_THEME__ACCENT_COLOR`, `SISYPHUS_UI_PALETTES__CORAL__TOKENS__TEXT_PRIMARY`, `SISYPHUS_UI_PALETTES__CORAL__TOKENS__ACCENT_BRAND`, `SISYPHUS_UI_LAYOUT__CHAT_MAX_WIDTH`, `SISYPHUS_UI_TYPOGRAPHY__LINE_HEIGHT` | отладочные override темы, токенов, геометрии и типографики; поставка — `config/ui.toml`. Токен адресуется только через имя палитры: плоский `SISYPHUS_UI_TOKENS__*` не читается |
| `SISYPHUS_REFLEX_FOLLOWER__POLL_INTERVAL_SECONDS`, `SISYPHUS_REFLEX_FOLLOWER__POLL_INTERVAL_ACTIVE_SECONDS`, `SISYPHUS_REFLEX_WATCHER__POLL_INTERVAL_SECONDS`, `SISYPHUS_REFLEX_WATCHER__RECONNECT_MAX_INTERVAL_SECONDS`, `SISYPHUS_REFLEX_HISTORY__PAGE_SIZE`, `SISYPHUS_REFLEX_ACTIVITY__EXPANDED_BY_DEFAULT`, `SISYPHUS_REFLEX_SHARING__ENABLED` | override follower/watcher/history/activity/sharing; базовый ритм опроса и ускоренный, пока пишется ответ (`0.4`/`0.12` с, второй не больше первого); watcher читает state-endpoint раз в секунду с потолком backoff `5` с (потолок не ниже базы); группы шагов всегда стартуют свёрнутыми, `EXPANDED_BY_DEFAULT` читается только для совместимости `ActivityUiState` и на `open` группы не влияет; дефолты — в `ReflexSettings` |
| `FILE_MEMORY_ENABLED`, `FILE_MEMORY_CURATOR_ENABLED`, `FILE_MEMORY_CURATOR_SCHEDULE_DAYS`, `FILE_MEMORY_CURATOR_SCAN_SECONDS`, `FILE_MEMORY_CURATOR_LEASE_SECONDS`, `FILE_MEMORY_CURATOR_BATCH_RUNS`, `FILE_MEMORY_CURATOR_MAX_INPUT_CHARS`, `FILE_MEMORY_REVISION_HISTORY_LIMIT`, `FILE_MEMORY_REVISION_RETENTION_DAYS`, `FILE_MEMORY_MAX_MEMORY_FILE_BYTES`, `FILE_MEMORY_CORE_MAX_CHARS`, `FILE_MEMORY_INBOX_MAX_ITEMS`, `FILE_MEMORY_USER_SKILLS_ENABLED`, `FILE_MEMORY_PRODUCT_MEMORY_ENABLED`, `FILE_MEMORY_SKILL_CURATOR_ENABLED`, `FILE_MEMORY_SKILL_CURATOR_SCHEDULE_DAYS`, `FILE_MEMORY_SKILL_CURATOR_SCAN_SECONDS`, `FILE_MEMORY_SKILL_CURATOR_LEASE_SECONDS`, `FILE_MEMORY_SKILL_PROPOSAL_MAX_SOURCES`, `FILE_MEMORY_SKILL_PROPOSAL_MAX_PER_JOB`, `FILE_MEMORY_SKILL_AUTOMODE_MAX_APPLIED_PER_JOB` | файловая память S3 (`FileMemoryConfig`): мастер-флаг выключен по умолчанию и отключает всю подсистему честно; лимиты ревизий/файлов/ядра/inbox, расписание и батч куратора, пользовательские скиллы, продуктовая память и куратор скиллов (по умолчанию выключен); отдельного `config/file_memory.toml` нет — дефолты класса |
| `INJECTION_SCANNER_DECISION_MODEL_ENABLED` | второй контур Pre-Injection Scanner (`InjectionScannerConfig`); по умолчанию `false` — ноль вызовов модели, детерминированный сканер активен всегда; файла `config/injection_scanner.toml` нет |
| `MCP_ENABLED`, `MCP_USER_CONNECTORS_ENABLED`, `MCP_TOOL_SEARCH_ENABLED`, `MCP_TOOL_SEARCH_NATIVE_ENABLED` | выключатель MCP и пользовательских коннекторов (оба `false`); мастер-выключатель поиска по MCP-инструментам (`true` при наличии MCP); opt-in provider-native поиска (по умолчанию `false`; только сертифицированный прямой OpenAI/Anthropic и без `fallback_providers`, иначе bind-ветка) |
| `NOTIFICATIONS_ENABLED` | колокольчик уведомлений: без флага нет ни иконки, ни записи событий |
| `LISTEN_NOTIFY_ENABLED`, `LISTEN_NOTIFY_RECONCILE_INTERVAL_SECONDS`, `LISTEN_NOTIFY_SECRET` | эмиссия `pg_notify` (канал — HMAC от `user_id` и секрета, сигнал ≤256 байт без PII): class default `false`, в `environment/.env.local.sample` и `.env.prod` включено после W7-замера 2026-12-27 (см. [src_ui_reflex](./src_ui_reflex.md)); ритм сверки UI-слушателя 10..15 с (дефолт 12); секрет сильнее `APPLICATION_KEY`/`REFLEX_SECRET_KEY`, в `prod` включённый режим без секрета запрещён инвариантом; DSN слушателя — `SISYPHUS_LISTEN_DSN`/`SISYPHUS_WORKER_LOCK_DSN`, без него `degraded` и polling fallback |
| `SCREENING_ENABLED`, `SCREENING_MODE`, `SCREENING_BACKEND`, `SCREENING_BASE_URL`, `SCREENING_API_KEY`, `SCREENING_TIMEOUT_MS`, `SCREENING_MAX_CALLS_PER_RUN`, `SCREENING_SAMPLE_RATE`, `SCREENING_CONTENT_MODE`, `SCREENING_TASKS__<TASK>__ENABLED` | pre-filter вызовов инструментов: мастер-флаг, режим (в v1 только `shadow`), бэкенд и адрес typesafe-endpoint, таймаут и пределы оценок на запуск, egress структурой/текстом, включение задачи по инструменту; поставка выключена, встроенных задач нет |
| `DECISION_MODELS_ENABLED`, `DECISION_MODELS_BACKEND`, `DECISION_MODELS_MODEL`, `DECISION_MODELS_BASE_URL`, `DECISION_MODELS_API_KEY`, `DECISION_MODELS_TIMEOUT_MS`, `DECISION_MODELS_MAX_CALLS_PER_RUN`, `DECISION_MODELS_ROUTER_ENABLED`, `DECISION_MODELS_AUTO_MODE_ENABLED`, `DECISION_MODELS_STEER_TRIAGE_ENABLED`, `DECISION_MODELS_STEER_TRIAGE_SIDE_BRANCH_MIN_CONFIDENCE`, `DECISION_MODELS_STEER_TRIAGE_MAX_SIDE_BRANCH_PER_RUN`, `DECISION_MODELS_GEARSHIFT_ENABLED`, `DECISION_MODELS_GEARSHIFT_ROUTE_LOW`, `DECISION_MODELS_GEARSHIFT_ROUTE_STANDARD`, `DECISION_MODELS_GEARSHIFT_ROUTE_HIGH`, `DECISION_MODELS_GEARSHIFT_EFFORT_LOW`, `DECISION_MODELS_GEARSHIFT_EFFORT_STANDARD`, `DECISION_MODELS_GEARSHIFT_EFFORT_HIGH`, `DECISION_MODELS_GEARSHIFT_LOW_THRESHOLD`, `DECISION_MODELS_GEARSHIFT_HIGH_THRESHOLD`, `DECISION_MODELS_GEARSHIFT_CLASSIFY_EVERY_CALLS`, `DECISION_MODELS_GEARSHIFT_MIN_DWELL_CALLS`, `DECISION_MODELS_GEARSHIFT_MAX_SHIFTS_PER_RUN`, `DECISION_MODELS_GEARSHIFT_BREAKER_REPEATS`, `DECISION_MODELS_AUTONOMY_ENABLED`, `DECISION_MODELS_AUTONOMY_HIGH_MIN_CONFIDENCE`, `DECISION_MODELS_AUTONOMY_UNATTENDED_MIN_CONFIDENCE`, `DECISION_MODELS_FORK_ADVISOR_ENABLED`, `DECISION_MODELS_FORK_ADVISOR_MIN_CONFIDENCE`, `DECISION_MODELS_SPECULATIVE_FORK_ENABLED`, `DECISION_MODELS_SPECULATIVE_FORK_ADJUDICATION_MIN_CONFIDENCE`, `DECISION_MODELS_SKILL_AUTOMODE_ENABLED`, `DECISION_MODELS_SKILL_AUTOMODE_MAX_RISK`, `DECISION_MODELS_SKILL_AUTOMODE_ALLOW_CREATE`, `DECISION_MODELS_ROUTES__FAST__PROVIDER`, `DECISION_MODELS_ROUTES__FAST__MODEL`, `DECISION_MODELS_ROUTES__FAST__CRITERIA` | decision models: мастер-флаг (по умолчанию `false`), backend `typesafe`/`openai`/`google`, модель/endpoint/ключ, таймаут и бюджет вызовов на запуск, независимые подфлаги (все требуют мастер-флага, `SPECULATIVE_FORK_ENABLED` — ещё и `FORK_ADVISOR_ENABLED`), пороги уверенности ForkAdvisor (`0.75`) и reverse-арбитража (`0.7`) в диапазоне `0.5..1.0`, порог и лимит pending-предложений SmartSteerTriage (значения по умолчанию `0.8` и `3`), CognitiveGearshift (маршруты/effort/пороги/dwell/лимит сдвигов/breaker), маршруты выбора моделей (пример `FAST`; секции `<ID>` адресуются так же); поставка выключена, ключ — только env |
| `SPEND_LIMITS_ENFORCEMENT_ENABLED`, `SPEND_LIMITS_MAX_COST_PER_USER_PER_DAY_USD`, `SPEND_LIMITS_MAX_COST_PER_RUN_USD`, `SPEND_LIMITS_CURRENCY`, `SPEND_LIMITS_SOURCE` | каркас spend-лимитов (USD, source `provider_api`): суммы — декларация, enforcement не реализован, `ENFORCEMENT_ENABLED=true` отвергается инвариантом |
| `SUBAGENT_TASKS_ENABLED`, `SUBAGENT_TASKS_AUTO_WAKE`, `SUBAGENT_TASKS_GOAL_DELEGATION_ENABLED`, `SUBAGENT_TASKS_MAX_CONVERSATION_ACTIVE_TASKS`, `SUBAGENT_TASKS_MAX_USER_ACTIVE_TASKS`, `SUBAGENT_TASKS_MAX_RUNNING_SUBAGENT_PER_USER`, `SUBAGENT_TASKS_BACKGROUND_WORKER_SLOTS`, `SUBAGENT_TASKS_DEADLINE_SEC`, `SUBAGENT_TASKS_CODE_WORKER_DEADLINE_SEC`, `SUBAGENT_TASKS_FAN_IN_MAX_WAIT_SEC`, `SUBAGENT_TASKS_MAX_AUTO_CONTINUATIONS`, `SUBAGENT_TASKS_MAX_WAKE_ATTEMPTS`, `SUBAGENT_TASKS_RESULT_MESSAGE_CHARS`, `SUBAGENT_TASKS_CHECK_CHUNK_CHARS`, `SUBAGENT_TASKS_BACKGROUND_AGE_BOOST_AFTER_SEC` | фоновые задачи саб-агентов (`SubagentTasksConfig`): мастер-флаг `enabled=false` запрещает новые задачи и поколения, `auto_wake=false` — автопродолжения, `goal_delegation_enabled=false` — делегирование из целей; лимиты активных задач разговора/пользователя, глобальная квота одновременно `running` `subagent`, фоновые слоты worker'а, сроки задач, fan-in, автопродолжения/попытки пробуждения, лимиты текста результата и порог aging фона; отдельного `config/subagent_tasks.toml` нет — дефолты класса |
| `MCP_RESULT_INLINE_MAX_CHARS`, `MCP_RESULT_PREVIEW_CHARS`, `MCP_RESULT_SLICE_MAX_CHARS` | Порог выдачи в сообщении (4000), превью (1500) и максимальная порция чтения (8000 символов) для больших результатов внешних read-only инструментов |
| `MCP_RESULT_MAX_ARTIFACT_BYTES`, `MCP_RESULT_MAX_TOTAL_BYTES`, `MCP_RESULT_MAX_ENTRIES`, `MCP_RESULT_TTL_SEC` | Временные ссылки действуют внутри запуска и процесса: 256 КиБ на результат, 4 МиБ и 64 записи на процесс, до 900 секунд без продления при чтении; это не постоянное хранилище |
| `SECRETS_VAULT_PROVIDER`, `SECRETS_VAULT_ACTIVE_KEK_VERSION`, `SECRETS_VAULT_REQUIRE_KEK_IN_PROD` | параметры `SecretsVaultConfig`: провайдер KEK (`env`), версия KEK по умолчанию и политика fail-closed в `prod`; отдельного `config/secrets_vault.toml` нет |
| `SISYPHUS_SECRETS_KEK_V<N>`, `SISYPHUS_SECRETS_KEK_ACTIVE` | ключи KEK Secret Vault (base64 32 байта или 64 hex-символа; активная версия сильнее конфигурации); значения — только env/secret mount, не TOML, не логи; ротация — `scripts/ops/rotate_secrets_kek.py` |
| `SECRETS_VAULT_DATABASE_URL` | DSN для ops-ротации Secret Vault (fallback `DATABASE_URL`), ошибки санитизируются |
| `SANDBOX_TMPFS_SIZE_MB`, `SANDBOX_WORKSPACE_TTL_SEC`, `SANDBOX_MAX_WORKSPACES_PER_USER`, `SANDBOX_MAX_TOTAL_WORKSPACES` | Лимит tmpfs Docker (64 МиБ), время жизни (3600 секунд), квота на владельца (5) и общая квота (50); эти настройки не разрешают production-запуск |
| `SANDBOX_MAX_FILE_BYTES`, `SANDBOX_DOCKER_RUNTIME`, `SANDBOX_MAX_OUTPUT_BYTES` | Предел размера файла (10 МиБ), имя runtime Docker и предел выдачи команды (100 000 байт) |
| `SANDBOX_ENABLED`, `SANDBOX_PROVIDER`, `SANDBOX_IMAGE`, `SANDBOX_FALLBACK_TO_VFS`, `SANDBOX_MEMORY_LIMIT`, `SANDBOX_CPU_LIMIT`, `SANDBOX_PIDS_LIMIT`, `SANDBOX_COMMAND_TIMEOUT_SEC`, `SANDBOX_E2B_API_KEY`, `SANDBOX_E2B_TEMPLATE`, `SANDBOX_E2B_TIMEOUT_SEC`, `SANDBOX_DOCKER_BIN` | опциональный материализованный sandbox-workspace: включение (только local/test), провайдер `docker`/`e2b`, образ, откат на VFS, лимиты контейнера, E2B-ключ (секрет) и шаблон, путь к Docker CLI; `SANDBOX_ENABLED` в production запрещён |
| `SISYPHUS_WSL_DISTRO` | WSL-дистрибутив для release БД с Windows-хоста |

`PersistenceConfig` дополнительно принимает
`PERSISTENCE_POOL__PREPARED_STATEMENTS=false` — отключает server-side prepared
statements для PgBouncer без их поддержки. `PHOENIX_CA_CERTIFICATE` относится к
`PhoenixTracingConfig`; в TOML он не хранится, потому что путь задаёт окружение.
Стандартная `OTEL_EXPORTER_OTLP_CERTIFICATE` — запасной источник того же CA:
единый resolver выбирает `PHOENIX_CA_CERTIFICATE` при наличии, отвергает
конфликт разных путей и нечитаемый/отсутствующий файл.

## LISTEN/NOTIFY (`LISTEN_NOTIFY_`)

`ListenNotifyConfig` (`src/infrastructure/config/listen_notify.py`, префикс
`LISTEN_NOTIFY_`, `config_files = ()`) управляет только эмиссией сигналов из
существующих транзакций (`select pg_notify`): `enabled` (дефолт `false`),
`reconcile_interval_seconds` (10..15, дефолт 12) и `secret`. Явный
`LISTEN_NOTIFY_SECRET` приоритетнее `APPLICATION_KEY` и `REFLEX_SECRET_KEY`; в
production включённый режим без секрета отвергается инвариантом. В поставке
`environment/.env.local.sample` и `environment/.env.prod` задают
`LISTEN_NOTIFY_ENABLED=true` после локального W7-замера; дефолт класса
остаётся `false` страховкой. Имя канала — `sisyphus_u_<hmac-sha256[:40]>`
(≤63 байт, без открытого `user_id`), payload — `{"entity_id","kind","seq"}`
≤256 байт без текста сообщений, документов и секретов. Сигналы уходят только при
commit транзакции: откат ничего не доставляет. DSN UI-слушателя в конфиг не
входит и читается из `SISYPHUS_LISTEN_DSN` с fallback на
`SISYPHUS_WORKER_LOCK_DSN`; без DSN слушатель остаётся в `degraded` и
работает polling fallback. `reconcile_interval_seconds` задаёт ритм сверки
активного слушателя для follower/watcher и fallback-опроса разделов.

## Хранилище исходных файлов (`STORAGE_`)

Режим и подключение читает `src/infrastructure/config/storage.py`; файла
`config/storage.toml` нет, значения приходят из окружения стенда. Что хранится
в бакете, как считается TTL и кто удаляет объект —
[src_infrastructure_storage](./src_infrastructure_storage.md).

| Переменные | Смысл |
|---|---|
| `STORAGE_BACKEND` | `postgres` (dev по умолчанию) или `s3`; в `prod` обязателен `s3` |
| `STORAGE_TTL_DAYS` | Заявленный срок исходных байтов (3 дня) в `StorageConfig.ttl_days`; lifecycle бакета его не задаёт, автоматический sweeper пока не реализован (долг в `docs/plans/plan.md`) |
| `STORAGE_ALLOW_DB_FALLBACK` | Разрешить запись байтов в PostgreSQL, когда S3 недоступен; только dev — в `prod` запрещён инвариантом |
| `STORAGE_S3__ENDPOINT_URL`, `STORAGE_S3__BUCKET`, `STORAGE_S3__ACCESS_KEY`, `STORAGE_S3__SECRET_KEY`, `STORAGE_S3__REGION`, `STORAGE_S3__ADDRESSING_STYLE`, `STORAGE_S3__CA_PATH` | Подключение к S3-совместимому хранилищу (SeaweedFS): endpoint, бакет, креды, регион, `path`-style адресация и CA для TLS; единый источник для приложения, compose и ops `storage_init`/`storage_probe`; секреты — только окружение или `enc:` |
| `SISYPHUS_S3_ACCESS_KEY`, `SISYPHUS_S3_SECRET_KEY` | Legacy-алиас dev-кредов SeaweedFS: compose читает `STORAGE_S3__*`, dev_stack переносит legacy в приложение, preflight проверяет оба имени |

## Предохранители, которые живут в конфиге

- `SearchConfig.max_query_chars` (дефолт 300) проверяется в `WebSearchService`
  до обращения к провайдеру: длинный запрос отклоняется с `invalid_command` и не
  тратит квоту разговора, поэтому цена и риск утечки PII не растут вместе с
  текстом. Схема инструмента `search_public_web` держит только верхнюю границу
  поля (2000), единый предел задаёт конфиг. HTTP-таймауты, попытки, backoff,
  джиттер, TLS, пул и статусы поиск берёт из `HttpConfig` (`HTTP_*`), а не из
  собственных копий.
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
  `support_widget_width`, `support_widget_height`). Эти поля не переопределяют вёрстку конкретного
  экрана: их читают `LAYOUT`, `TYPE` и `COMPONENTS` из
  `src/ui_reflex/design/layout.py`.
- `ReflexSettings.config_files = ()`: отдельный TOML для UI-адаптера не читается;
  значения держатся в дефолтах класса (`follower`, `watcher`, `history`,
  `activity`, `sharing`) и переопределяются env. Поля `rx.Config`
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
