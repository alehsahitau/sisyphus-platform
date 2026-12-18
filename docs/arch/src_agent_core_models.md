# src/agent_core/models — провайдеры и `BaseChatModel`

Задача слоя: по имени профиля из `LLMConfig` (`config/llm.toml`) выдать готовый
`BaseChatModel` для `create_deep_agent`.

```text
models/
├── settings.py   # ProviderKind, профили, LLMConfig (env_prefix='LLM_')
├── providers.py  # реестр ProviderKind -> builder, rate limiter, ленивые импорты
├── factory.py    # get_chat_model(), кэш, check_provider()
└── errors.py     # ChatModelError -> UnknownProvider / ProviderNotInstalled / ProviderConfig
```

## Модель конфигурации

- Профили — **именованные типизированные секции** (`ollama`, `mistral`, `openai`,
  `deepseek`), а не `dict`: env `LLM_OLLAMA__NUM_CTX=16384` меняет одно поле,
  не затирая остальные. Словарь ломался бы, потому что `env`-источник заменяет
  весь дефолтный dict.
- OpenAI-совместимые шлюзы (OpenRouter, vLLM, LM Studio, LiteLLM) живут в
  `custom` как `CustomProviderProfile` с обязательным `base_url` и опциональным
  `default_headers`. Задаются секцией `[custom.<name>]` или JSON-переменной
  `LLM_CUSTOM`.
- Базовые URL для health-check (`[base_urls]`), имена env-переменных с ключами
  (`[api_key_env_vars]`) и `health_check_timeout` — в `config/llm.toml`.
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
- `[user_providers]` — гейт исполнения и лимит на пользователя: при выключенном
  флаге сохранённые провайдеры не исполняются и не попадают в каталог моделей.
  Их endpoint/протокол/модели живут в БД
  (`docs/arch/src_infrastructure_llm.md`), ключ — только в памяти сессии; в
  `LLMConfig` их нет, потому что это пользовательские данные, а не конфиг
  установки.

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

## Скаутинг reasoning

`ReasoningCapabilityService` (`src/agent_core/models/capabilities.py`) —
read-only: он не меняет конфиг и не вызывается на пользовательском ходе.
Источники и приоритет:

| Источник | Где | Что даёт |
|---|---|---|
| Ручной | `[capabilities."provider:model"]` в `config/llm.toml` | политика стенда; сильнее live API |
| Ollama | `POST /api/show` | `capabilities` содержит `thinking`; `thinking.values/default` |
| DeepSeek | `GET /models` | `effort.supported_levels`, `effort.default_level` |
| OpenCode / OpenAI-compatible | `GET /models` | `capabilities.reasoning.{supported,effort,toggle,budget}`, `supported_parameters` |
| Anthropic | `GET /v1/models` | `capabilities.effort`, `capabilities.thinking` (парсер есть; live-скаутинг для пользовательских Anthropic-провайдеров — следующий шаг) |
| LangChain profile | `model.profile` | `reasoning_output`, `reasoning_effort_levels/default` (offline fallback) |
| OpenAI | `/models` не отдаёт capability | используйте `model.profile` или ручную секцию |

`ReasoningCapability` нормализует `supported/levels/default/toggle/budget` и
всегда несёт `source` + `source_ref`. Ошибка провайдера не поднимается наружу:
возвращается `unknown`, а причина пишется `WARNING` без ключей.

Диагностика: `make model-capabilities ARGS="--provider deepseek"` (JSON —
`--json`). Startup-скаутинг не включён: сетевые запросы не должны задерживать
старт и влиять на детерминированный gate. Пользовательские провайдеры
(`user_providers`) в этот каталог не входят: для них источник — `model.profile`
собранной модели или ручная секция.

После изменения `[models.*]`/`[capabilities.*]` недостаточно перечитать конфиг:
`LLMConfig.reload()` → `reset_model_cache()` → `default_registry().clear_cache()`.
Иначе скомпилированные графы останутся на старом экземпляре модели.
Runtime-переопределение reasoning (UI-пикер) в этот слой не входит; до его
согласования статический каталог остаётся единственным источником
`reasoning_effort`.

## Нюансы конструкторов

| Пакет | Что важно |
|---|---|
| `langchain-ollama` 1.2.0 | Нет `timeout`/`max_retries`; таймаут — через `client_kwargs`. `num_predict` — аналог `max_tokens`. `validate_model_on_init=False`, иначе синхронный сетевой вызов в конструкторе |
| `langchain-mistralai` 1.2.1 | Поле `endpoint` (alias `base_url`); `timeout: int`, поэтому `round(profile.timeout)`; ключ читается из `MISTRAL_API_KEY` |
| `langchain-deepseek` 1.2.1 | `api_base` (alias `base_url`, дефолт `https://api.deepseek.com/v1`); V3 — стандартный JSON `tool_calls`, self-hosted R1 — XML `<thinking>` |
| `langchain-openai` 1.8.10 | Рабочий путь для OpenAI и `custom`-шлюзов; провайдер-специфичные поля (метаданные роутинга OpenRouter) стандартный класс не разбирает — нужен `register_builder` |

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
идентификатором сессии работает и в чате, и в каталоге моделей.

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
`tests/unit/agent_core/test_model_capabilities.py`.
