# Пользовательские LLM-провайдеры (`src/infrastructure/llm`)

> Дата: 2026-11-06. Пользователь сам задаёт endpoint, протокол совместимости и
> список моделей; ключ хранится зашифрованным в Secret Vault, а не в
> `app.user_llm_providers` или UI-state. Выбранная модель применяется к запуску
> и определяет harness-профиль.

## Зачем

Встроенных профилей `config/llm.toml` недостаточно: один шлюз (OpenCode Zen,
OpenRouter, vLLM) отдаёт модели разных семейств с разными протоколами и разной
ценой. Пользователю нужен свой endpoint и свой ключ без правки конфигов сервера.

## Инварианты

1. **Ключ — в Secret Vault.** Он шифруется в `app.user_secrets` (область
   `llm_provider`, привязка `provider.<provider_id>`); `save_key`/`clear_key`/
   `probe` работают через `UserSecretsService`, а `app.user_llm_providers`,
   `app.run_inputs`, UI-state и логи значения не содержат. Запуск получает
   только непрозрачные `secret_refs`; worker разрешает ключ на границе сборки
   модели с проверкой владельца, отзыва и `allowed_hosts` (`base_url`).
2. **Владение.** Все операции проверяют `user_id`; чужой провайдер невидим и
   неисполним. Единый `ModelResolver` проверяет это до сборки клиента.
3. **Протокол — закрытый набор.** `openai_chat`, `openai_responses`, `anthropic`,
   `ollama`. Имя бренда не угадывается: пользователь выбирает протокол. Общий
   протокольный factory (`src/agent_core/models/protocols.py`) используется и
   app-, и user-провайдерами.
4. **URL валидируется.** `http`/`https` без `userinfo`/fragment; локальные и
   приватные адреса запрещены, пока пользователь явно не разрешит приватную сеть
   (локальная модель). DNS-rebinding остаётся остаточным риском. App-URL задаёт
   оператор установки: loopback llama.cpp разрешён без SSRF-гарда пользователя.
5. **Модель подтверждается сервером.** `modes.model` имеет вид
   `provider_id:model`; идентификатор проверяется по формату, владелец — по БД.
   Для пользовательского провайдера модель обязательна и должна входить в его
   известный список (`allowed_models`).
6. **Кэш графов учитывает выбор и не заменяет разрешение.** Ключ кэша —
   `(agent, user, provider, model, revision, отпечаток метаданных секрета
   (secret_id/updated_at), поколение привязки, отпечаток capability модели)`;
   значение ключа в ключ кэша не попадает, но смена/отзыв секрета даёт промах.
   Смена окна контекста/уровней reasoning пересобирает middleware-пороги;
   смена middleware-зависимостей реестра (`bind_middleware_deps`) сдвигает
   поколение и пересобирает граф, поэтому per-user кэш не выдаёт стек,
   собранный под старые зависимости. Пользовательская модель собирается
   `_chat_model` из `SecretValue` и не кэшируется общим кэшем `get_chat_model`.
   Инвалидация каталога действует только в процессе,
   где вызван сценарий, поэтому провайдер перепроверяется по первичному ключу
   (владение, `enabled`, глобальный флаг) и перед выдачей из кэша, и перед
   публикацией только что собранного графа. Отозванный провайдер даёт
   типизированный отказ, а не закэшированный или устаревший граф. Остаточное окно
   между финальной проверкой и записью закрывается не ещё одним чтением, а
   поколением на ключ; в практическом сценарии отзыв до завершения сборки уже
   отсекается.
7. **Глобальный флаг — гейт исполнения.** `LLMConfig.user_providers.enabled = false`
   (`LLM_USER_PROVIDERS__ENABLED=false` или секция `[user_providers]` в
   `config/llm.toml` при отличии от дефолта) блокирует не только `add`, но и
   исполнение уже сохранённых провайдеров и их модели в каталоге; селектор
   получает флаг из composition root.

## Единый каталог и `ModelResolver`

`ProviderCatalog` (`src/application/llm/catalog.py`) — runtime read-model
app- и пользовательских соединений без секретов:

- app-записи строятся из существующего `LLMConfig`
  (`src/infrastructure/llm/app_connections.py`): типизированные профили,
  `custom.*`, серверный провайдер как `server`; новых секций `[providers]` нет.
  Метаданные (`label`, `models`, `default_model`, `user_selectable`,
  `allowed_models`, `no_auth`, `credential_ref`) берутся из профиля.
- пользовательские записи читаются owner-scoped из репозитория; глобальный
  `user_providers.enabled` отсекает их до чтения;
- `purpose=internal` видит только app-соединения (включая `user_selectable=false`);
  пользовательский CHAT-выбор видит только `user_selectable=true` и свои записи;
- id app-соединений (включая `ollama`, `mistral`, `openai`, `deepseek`, `server`,
  `qwen3` и имена custom) зарезервированы: `UserLLMProviderService.add`
  отклоняет создание пользовательского провайдера с таким id;
- `models_for` учитывает `allowed_models` и отдаёт динамические модели `server`
  из кэша `/models`.

`ModelResolver` (`src/application/llm/resolver.py`) владеет разрешением
`(user_id, provider, model, purpose)` и типизированными ошибками с кодами
`unknown_provider`, `forbidden`, `model_not_allowed`, `missing_credential`,
`egress`. Он проверяет видимость/allowlist/владение/включённость, наличие
ключа и egress хоста до сборки клиента; `ResolvedModel` не содержит значения
ключа. Значение разрешается отдельно (`resolve_credential`/
`resolve_credential_sync`) на границе сборки: для user — через Secret Vault и
снимок `secret_refs`/`allowed_hosts`, для app — через
`src/infrastructure/llm/credentials.py` (`api_key`/`credential_ref`/глобальная
env-переменная вида). Отказ не подменяется молчаливым fallback на default.
`src/infrastructure/llm/app_models.py` собирает app-модель по разрешённой цели
через `get_chat_model_for_target` (аргументы `[models.*]`, кэш и pricing
сохранены).

`ResolveAgentSelectionUseCase`, `UserLLMProviderService.catalog()`,
`server_provider()`, `UserAgentProvider` и decision-model маршруты используют
этот каталог/резолвер. Поля `[models.*]` и capability-резолвер не меняют
приоритет manual > live > profile.

## Слои

| Слой | Где | Что делает |
|---|---|---|
| Домен | `src/domain/llm_provider.py`, `src/domain/llm_resolution.py` | `UserLLMProvider`, протоколы, URL-валидация, `ProviderConnection`, `ModelPurpose`, ошибки разрешения |
| DTO | `src/application/llm/dto.py` | команды, `UserLLMProviderView`, `ModelOptionView`, `ResolvedModel` |
| Каталог/резолвер | `src/application/llm/catalog.py`, `resolver.py` | read-model app/user соединений и разрешение выбора с типизированными отказами |
| Порты | `src/application/llm/ports.py` | репозиторий, проверка ключа, каталог `/models`, `AppLLMCredentialPort` |
| Сценарий | `src/application/llm/service.py` | add/list/delete/enable, каталог моделей, `save_key`/`clear_key`/`probe` через Secret Vault; `key_configured`/`key_hint`; резерв app-id; удаление отзывает секрет |
| Серверный каталог | `src/application/llm/server_catalog.py` | кэш `/models` на ttl и модель по умолчанию |
| Хранилище | `src/infrastructure/persistence/llm/llm_provider_*.py` | память/PostgreSQL, без секретов |
| App-соединения | `src/infrastructure/llm/app_connections.py`, `credentials.py` | `LLMConfig` → `ProviderConnection`; ключ профиля/`credential_ref`/env на границе клиента |
| Клиенты | `src/agent_core/models/protocols.py`, `src/infrastructure/llm/user_models.py`, `app_models.py`, `model_catalog.py` | общий протокольный factory; `GET /models` с разбором capability-метаданных |
| Capability | `src/infrastructure/llm/capability_resolver.py` | адаптер `ReasoningCapabilityService` для каталога и приёма хода; manual > live > profile |
| Куратор памяти | `src/infrastructure/agent_runtime/memory_curator.py` | `RegistryMemoryCuratorAgent`: эфемерный вызов скрытого `memory_curator` через `AgentRegistry`, structured output `CuratorDecision` |
| Агенты | `src/bootstrap/agents/user_agents.py` | выбор модели через `ModelResolver`, кэш графов, разрешение ключа из Vault на границе сборки модели с egress-guard |
| UI | `src/ui_reflex/workspace/sections/settings.py`, `src/ui_reflex/workspace/components/settings.py` | настройки провайдеров; форма однократно передаёт ключ в сервис, показывает `key_configured`/`key_hint` |

### Модель куратора памяти

Отдельного LLM-экстрактора памяти нет. `RegistryMemoryCuratorAgent`
(`src/infrastructure/agent_runtime/memory_curator.py`) берёт эфемерный handle
скрытой спеки `memory_curator` из `AgentRegistry`, форматирует вход
изолированными недоверенными блоками и возвращает структурированный
`CuratorDecision`; вызов не передаёт `thread_id`/`user_id` и не оседает в
checkpoint. Ошибка модели/пустой/невалидный ответ типизируются
`MemoryCurationAgentError` с машинным кодом. Детали контракта —
[src_agent_core_memory](./src_agent_core_memory.md), очереди и валидации —
[src_application_memory](./src_application_memory.md). Тесты —
`tests/unit/infrastructure/test_memory_curator_adapter.py`,
`tests/unit/agent_core/test_memory_curator_agent.py`,
`tests/unit/application/test_memory_workspace_curation.py`.

## Серверный провайдер по умолчанию

Стенд может задать одного OpenAI-совместимого провайдера, доступного всем:
`LLM_SERVER_PROVIDER__*` (`enabled`, `label`, `base_url`, `model`, `api_key`,
`headers`, `user_agent`).
`LLMConfig` публикует его как обычный профиль `server`, поэтому чат собирает
модель по паре `server:<model>` тем же путём, что и пользовательские провайдеры.

- Каталог моделей — `GET {base_url}/models` в контракте OpenAI (`data[].id`).
  Его читает `OpenAIModelCatalog`, разбирая `context_length`/`top_provider`,
  modalities/vision/tools и `capabilities.reasoning` в `ModelDescriptor`;
  `ServerProviderCatalog` кэширует дескрипторы и id на `models_ttl_sec`.
  Отказ провайдера не ломает селектор — показывается модель по умолчанию.
  `UserLLMProviderService.catalog()` обогащает опции метаданными (manual >
  live-дескриптор > `model.profile` > unknown) и брендом модели; селектор
  показывает контекст/vision/tools/reasoning во всплывающей подсказке и
  предлагает только реальные уровни reasoning выбранной модели. HTTP-клиенты каталога и probe (`user_models.py`) идут через
  `http_factory` (`single_shot`/`guarded`, `trust_env=False`, без ретраев):
  проверка ключа — ровно один запрос.
- `401/403` — критический отказ (ключ или доступ), `5xx` и сеть — временный;
  причина уходит в лог и в сообщение кнопки «Загрузить модели».
- Селектор чата получает модели провайдера из `UserLLMProviderService.catalog()`
  вместе со встроенными и пользовательскими; карточка в «Настройках» показывает
  подпись, адрес и кэш моделей.
- Ключ живёт только в окружении: в TOML и в БД его нет.
- `headers` и `user_agent` уходят в каждый запрос и в каталог: шлюзы вроде
  OpenCode Go требуют идентификатор сессии (`x-opencode-session`) и просят не
  выдавать себя за SDK. `base_url` включает суффикс версии (`/v1`): без него
  шлюз отвечает `404`, и это видно в терминальной ошибке запуска.

## Эксплуатация

- Таблица `app.user_llm_providers`; удаляется вместе с аккаунтом; ключ хранится
  отдельно в `app.user_secrets` и отзывается при удалении провайдера best-effort
  (ошибка отзыва логируется, удаление не отменяется).
- Ключ проверяется `GET /models` (Anthropic — свой заголовок, Ollama — `/api/tags`);
  `probe` разрешает ключ server-side по привязке владельца и egress-хосту
  `base_url`, поэтому значение не возвращается в UI; при отсутствии/отзыве
  ключа сетевой запрос не выполняется (`missing_key`), а нарушение egress
  поднимает `SecretEgressViolationError`.
  `404` означает «проверка невозможна», а не «ключ неверный».
- Запуск с выключенным, удалённым или чужим провайдером завершается типизированной
  ошибкой, без молчаливой подмены модели; проверка выполняется и при промахе, и при
  попадании в кэш графов, и перед публикацией только что собранного графа. Поэтому
  HITL-resume, взявший провайдера из записи запуска, тоже получает отказ, а не
  старый граф.
- Отзыв вступает в силу в любом процессе, включая сборку, начатую до него: цена —
  одно чтение провайдера по первичному ключу на обращение, без межпроцессной шины
  событий.
- Каталог `UserLLMProviderService.catalog()` строится из `ProviderCatalog`, а не
  из отдельного обхода репозитория: скрытые `user_selectable=false`, policy и
  allowlist моделей применяются одинаково в селекторе, выборе и рантайме.
  `server_provider()` отдаёт поля того же `server`-соединения и кэш `/models`.
- Тесты нового каталога/резолвера: `tests/unit/application/test_llm_provider_catalog.py`,
  `tests/unit/application/test_llm_model_resolver.py`,
  `tests/unit/agent_core/test_model_protocols.py`,
  `tests/unit/infrastructure/test_decision_models_provider_catalog.py`.
