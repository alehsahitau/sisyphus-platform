# src/agent_core/models — провайдеры и `BaseChatModel`

Задача слоя: по имени профиля из `LLMConfig` (`config/llm.toml`) выдать готовый
`BaseChatModel` для `create_deep_agent`.

```text
models/
├── settings.py   # ProviderKind, профили, LLMConfig (env_prefix='LLM_')
├── providers.py  # реестр ProviderKind -> builder, rate limiter, ленивые импорты
├── factory.py    # get_chat_model()/get_chat_model_for_target(), кэш, check_provider()
├── protocols.py  # build_protocol_chat_model: общий SDK-клиент по протоколу
├── capabilities.py # скаутинг возможностей модели: live/manual/profile, TTL-кэш
├── metadata.py     # нормализованная capability и парсеры `/models`/`/api/show`/profile
├── identity.py   # единый get_model_identifier/get_model_provider
└── errors.py     # ChatModelError -> UnknownProvider / ProviderNotInstalled / ProviderConfig
```

## Identity модели

`get_model_identifier(model)` и `get_model_provider(model)` (`identity.py`) —
единственный источник пары `(id, provider)` для фабрики агентов, harness-профилей,
capability-каталога и логов. Приоритет идентификатора повторяет pinned
`deepagents`: непустые `model_name`, затем `model`, затем fallback на
`_get_ls_params()` (`ls_model_name`/`model_name`/`model`). Провайдер берётся из
`_get_ls_params()['ls_provider']`; исключение или не-отображение
`_get_ls_params()` не роняет сборку и трактуется как отсутствие провайдера.

## Модель конфигурации

- Профили — **именованные типизированные секции** (`ollama`, `mistral`, `openai`,
  `deepseek`), а не `dict`: env `LLM_OLLAMA__NUM_CTX=16384` меняет одно поле,
  не затирая остальные. Словарь ломался бы, потому что `env`-источник заменяет
  весь дефолтный dict.
- OpenAI-совместимые шлюзы (OpenRouter, vLLM, LM Studio, LiteLLM) живут в
  `custom` как `CustomProviderProfile` с обязательным `base_url` и опциональным
  `default_headers`. Задаются секцией `[custom.<name>]` или JSON-переменной
  `LLM_CUSTOM`.
- Базовые URL для health-check (`base_urls`), имена env-переменных с ключами
  (`api_key_env_vars`) и `health_check_timeout` имеют дефолты в `LLMConfig`;
  `config/llm.toml` и env (`LLM_*`) задают только отличия.
- Метаданные app-провайдера для каталога и политики выбора: `label` (подпись),
  `models` (известные модели селектора), `user_selectable` (скрыть соединение из
  пользовательского выбора, оставив internal-назначению), `allowed_models`
  (allowlist моделей; пусто — допустима любая валидная модель), `no_auth`
  (явно без ключа, например локальный llama.cpp). `ProviderProfile.model`
  остаётся моделью по умолчанию; свойство `default_model` возвращает её же.
- `ApiProviderProfile.credential_ref` — имя переменной окружения с ключом для
  конкретного профиля (`[custom.<name>]`). Это ссылка, а не секрет: она
  позволяет нескольким custom-endpoint'ам иметь разные ключи; исторические
  глобальные `api_key_env_vars` остаются fallback. Значения ключей не попадают
  в read-model каталога, `ProviderConnection` и кэш.
- `params: dict[str, Any]` — сквозной проброс kwargs конструктора без правки кода.
- `[models."provider:model"]` — аргументы генерации для конкретной модели:
  `temperature`, `top_p`, `top_k`, `min_p`, `presence_penalty`,
  `frequency_penalty`, `repetition_penalty`, `seed`, `max_tokens`,
  `reasoning_effort`, `verbosity`, `extra_body` и `omit`. Провайдер в ключе
  нормализуется в нижний регистр, идентификатор модели — нет.
  Порядок: базовый профиль → `[models.*]` → `AgentSpec.model_params`;
  `omit` применяется последним и очищает поле и его SDK-алиас в `params`.
  Неподдерживаемый провайдером аргумент — ошибка загрузки конфига, а не
  молчаливое игнорирование.
- `LLMConfig.user_providers` — гейт исполнения и лимит на пользователя: при
  выключенном флаге сохранённые провайдеры не исполняются и не попадают в
  каталог моделей (`LLM_USER_PROVIDERS__ENABLED=false` или секция TOML
  `[user_providers]` при необходимости отличия от дефолта).
  Их endpoint/протокол/модели живут в БД (`docs/arch/src_infrastructure_llm.md`),
  ключ — зашифрованным в Secret Vault (`app.user_secrets`), а не в `LLMConfig`
  и не в `app.user_llm_providers`; в `LLMConfig` их нет, потому что это
  пользовательские данные, а не конфиг установки.

## Сборка и кэш

1. `get_chat_model(provider=None, **overrides)` берёт профиль из `LLMConfig.load()`.
2. Overrides валидируются через `type(profile).model_validate`, а не
   подставляются вслепую: `temperature='hot'` → `ProviderConfigError`.
3. Билдер по `ProviderKind` собирает класс; `None`-значения отбрасываются,
   чтобы не перебивать дефолты интеграций.
4. Кэш по ключу `(имя профиля, отпечаток профиля)`, отпечаток —
   `repr(sorted(model_dump(mode='json')))`. В `mode='json'` `SecretStr`
   сериализуется как `**********`, поэтому секретов в ключе нет.
5. Кэш **не потокобезопасен по записи** и рассчитан на один event loop
   процесса. `reset_model_cache()` — для тестов и горячей перезагрузки.

Почему нет `with_fallbacks`: `create_agent` ждёт `str | BaseChatModel`, а
`Runnable.with_fallbacks()` возвращает `RunnableWithFallbacks` и ломает контракт.
Деградация провайдеров решается `ModelFallbackMiddleware` в агенте.

После `ModelResolver` (каталог app/user соединений, `src/application/llm/`)
сборка app-модели идёт через `get_chat_model_for_target`: резолвер уже проверил
видимость, allowlist и credential, а фабрика подставляет разрешённые provider и
model, сохраняя `[models.*]`, cache и pricing. Публичный `get_chat_model`
остаётся входом для остальных сценариев.

## Общий протокольный factory

`src/agent_core/models/protocols.py::build_protocol_chat_model` создаёт SDK-клиент
по закрытому протоколу: `openai_chat`, `openai_responses`, `anthropic`, `ollama`.
Его используют и app-профили (`openai`, `openai_compatible`, `ollama`), и
пользовательские провайдеры (`src/infrastructure/llm/user_models.py`). Типизированные
app-профили `mistralai`/`deepseek` сохраняют собственные SDK-билдеры и маппинг
аргументов. Ключ передаётся только в конструктор клиента на границе сборки;
для явного `no_auth`/loopback OpenAI-совместимого соединения SDK получает
несохраняемый placeholder. `openai_responses` отключает серверное хранение
(`store=False`, `include=['reasoning.encrypted_content']`), `ollama` передаёт
таймаут через `client_kwargs`.

## Аргументы генерации

`[models."provider:model"]` в `config/llm.toml` задаёт аргументы запроса без
правки кода. Значения применяются при сборке `BaseChatModel`, поэтому `omit`
честно убирает поле из запроса, а не передаёт `null`.

| Провайдер | Поддержано | Особенности |
|---|---|---|
| Ollama | temperature, top_p, top_k, repetition_penalty, seed, max_tokens, reasoning_effort | атрибуты `ChatOllama`; `max_tokens` → `num_predict`, `repetition_penalty` → `repeat_penalty`, `reasoning_effort` → `reasoning` |
| Mistral | temperature, top_p, seed, max_tokens, reasoning_effort | `seed` → `random_seed` |
| OpenAI | temperature, top_p, presence_penalty, frequency_penalty, seed, max_tokens, reasoning_effort, verbosity | `top_k`/`min_p`/`repetition_penalty` не поддержаны |
| DeepSeek | temperature, top_p, presence_penalty, frequency_penalty, seed, max_tokens, reasoning_effort | `verbosity` не поддержан |
| OpenAI-compatible | как OpenAI + top_k, min_p, repetition_penalty, extra_body | нестандартные поля — через `extra_body` |

`params` остаётся escape hatch, но не может перекрывать типизированный аргумент
или его SDK-алиас (`num_predict`, `random_seed`): такая пара валит загрузку
конфига.

## Возможности модели и reasoning

`ReasoningCapabilityService` (`models/capabilities.py`) и парсеры
`models/metadata.py` — read-only: они не меняют конфиг. Модель `ReasoningCapability`
несёт tri-state `vision`/`tools`/`reasoning_known`, `context_window`, уровни
`levels`/`default`/`toggle`/`budget`, а также `source`/`source_ref`. Отсутствие
данных — `None`/`unknown`, а не выдуманный `False`.

Приоритет источников: **ручной `[capabilities."provider:model"]` > live
`/models` или `/api/show` > `model.profile` LangChain > `unknown`**. Ручная
секция задаёт `supported/levels/default/toggle/budget`, а также
`context_window`, `vision`, `tools`; она сильнее live и является авторитетной
политикой: при её наличии live API не опрашивается, а отсутствующие поля
добираются из переданного кэша каталога/`model.profile`.

| Источник | Где | Что даёт |
|---|---|---|
| Ручной | `[capabilities."provider:model"]` | поля политики стенда; сильнее live API |
| Ollama | `POST /api/show` | `capabilities` (`thinking`/`vision`/`tools`), `thinking.values/default`, окно `model_info`/`num_ctx` |
| DeepSeek | `GET /models` | `effort.supported_levels/default_level` и метаданные записи |
| OpenCode / OpenAI-compatible / OpenRouter | `GET /models` | `capabilities.reasoning.{supported,effort,toggle,budget}`, `context_length`/`top_provider`, modalities, `tools`, `supported_parameters` |
| Anthropic | `GET /v1/models` | парсер `capabilities.effort`/`thinking`; профиля Anthropic в `LLMConfig` пока нет |
| LangChain profile | `model.profile` | `reasoning_output`, `reasoning_effort_levels/default`, `max_input_tokens`, `image_inputs`, `tool_calling` |
| unknown | — | все поля `None`, `reasoning_known=False` |

`resolve()` использует live с TTL/LRU-кэшем, `resolve_offline()` — manual >
свежий live-кэш/переданный дескриптор каталога > profile, `resolve_cached()` —
только кэш. Ошибка провайдера не поднимается наружу: возвращается `unknown`, а
причина пишется `WARNING` без ключей. Для серверного каталога `/models`
дескрипторы моделей кэширует `ServerProviderCatalog`, а
`ModelCapabilityResolver` (`infrastructure/llm/capability_resolver.py`) отдаёт
плоский `ModelCapability` для каталога и приёма хода.

Runtime-выбор из UI-пикера поддержан: `UserAgentProvider` разрешает capability
выбранной модели, кладёт `context_window`/`reasoning_capability` в
`AgentHandle`, а `ReasoningEffortMiddleware` применяет уровень к запросу модели
(для OpenAI Chat Completions с tools `reasoning_effort` не отправляется;
`auto` не переопределяет `[models.*]`). `AcceptTurnUseCase` и
`StartForkedTurnUseCase` проверяют явный уровень по capability до записи
запуска; неизвестная capability не блокирует ход, подтверждённый отказ —
`InvalidCommandError(reason=unsupported_reasoning)`. Ключ кэша графов включает
отпечаток capability, поэтому смена метаданных пересобирает стек с новыми
порогами контекста.

Бренд модели для UI выводится из идентификатора `src/domain/model_brand.py`
(`qwen`, `deepseek`, `openai`, `anthropic`, `google`, `mistral`, `meta`,
`moonshot`, `zhipu`, `xai`); неизвестное имя даёт пустой бренд и нейтральный
знак.

После изменения `[models.*]`/`[capabilities.*]` недостаточно перечитать конфиг:
`LLMConfig.reload()` → `reset_model_cache()` → `default_registry().clear_cache()`.
Иначе скомпилированные графы останутся на старом экземпляре модели.

Диагностика: `make model-capabilities ARGS="--provider deepseek"` (JSON —
`--json`). Startup-скаутинг не включён: сетевые запросы не должны задерживать
старт и влиять на детерминированный gate.

## Нюансы конструкторов

| Пакет | Что важно |
|---|---|
| `langchain-ollama` 1.2.0 | Нет `timeout`/`max_retries`; таймаут — через `client_kwargs`. `num_predict` — аналог `max_tokens`. `validate_model_on_init=False`, иначе синхронный сетевой вызов в конструкторе |
| `langchain-mistralai` 1.2.1 | Поле `endpoint` (alias `base_url`); `timeout: int`, поэтому `round(profile.timeout)`; ключ читается из `MISTRAL_API_KEY` |
| `langchain-deepseek` 1.2.1 | `api_base` (alias `base_url`, дефолт `https://api.deepseek.com/v1`); V3 — стандартный JSON `tool_calls`, self-hosted R1 — XML `<thinking>` |
| `langchain-openai` 1.8.11 | Рабочий путь для OpenAI и `custom`-шлюзов; провайдер-специфичные поля (метаданные роутинга OpenRouter) стандартный класс не разбирает — нужен `register_builder` |

`LocalProviderProfile.reasoning` принимает `bool` или уровень
(`low`/`medium`/`high`/`max`). Env отдаёт строку, поэтому валидатор
`_normalize_reasoning` превращает `true/false/1/0/yes/no/on/off` в `bool`,
иначе Ollama отвечает `400 invalid think value`.

## Серверный провайдер стенда

Секция `[server_provider]` (`LLM_SERVER_PROVIDER__*`) описывает одного
OpenAI-совместимого провайдера, которого задаёт стенд. При `enabled = true`
`LLMConfig` регистрирует его как профиль `server` в `custom`, поэтому
`get_chat_model('server', model=...)` работает без отдельной ветки рантайма.
`base_url` и `model` обязательны: без них профиль не собрать, и конфиг падает
на валидации, а не на первом запросе. `headers` и `user_agent` переносятся в
`CustomProviderProfile.default_headers`, поэтому шлюз с обязательным
идентификатором сессии работает и в чате, и в каталоге моделей. Профиль
получает `label` из секции, модели — `(model)`, `no_auth` и ссылку
`credential_ref='LLM_SERVER_PROVIDER__API_KEY'` (значение ключа остаётся в
окружении/Secret Vault).

## Rate limiting

`ProviderProfile.rate_limit_rps` (`float | None`, `> 0`) и
`resolve_rate_limiter()` создают и кэшируют общий `InMemoryRateLimiter` на
профиль: параллельные вызовы основного агента и саб-агентов делят один лимит.

## Диагностика

`check_provider()` — отдельная асинхронная проверка через
`create_async_http_factory(attempts=1)`: для Ollama `/api/tags` с проверкой тега,
для внешних API `/models` с `Authorization: Bearer ...`.

`check_default_provider_on_startup()` вызывается из
`AppContainer.ensure_runtime_ready()`: сетевые сбои не поднимаются наружу,
деградация логируется `WARNING` (провайдер, модель, доступность), успех —
`DEBUG`. Старт воркеров при этом продолжается, а ошибка провайдера
локализуется в run/job.

Поставка не задаёт активную модель Ollama: `LocalProviderProfile.model` по
умолчанию пустая строка, а `get_chat_model()` с пустой моделью поднимает
`ProviderConfigError` при сборке модели (а не падение старта процесса).

## Тесты

`tests/unit/test_llm_pricing.py`, `test_models_rate_limiter_and_health.py`,
`tests/unit/infrastructure/test_configs_and_masking.py`,
`tests/unit/agent_core/test_model_args.py`,
`tests/unit/agent_core/test_model_capabilities.py`,
`tests/unit/agent_core/test_model_protocols.py` (общий factory протоколов),
`tests/unit/application/test_llm_provider_catalog.py` и
`test_llm_model_resolver.py` (каталог/резолвер).
