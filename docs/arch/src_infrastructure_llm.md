# Пользовательские LLM-провайдеры (`src/infrastructure/llm`)

> Дата: 2026-11-06. Пользователь сам задаёт endpoint, протокол совместимости и
> список моделей; ключ не хранится в БД. Выбранная модель применяется к запуску
> и определяет harness-профиль.

## Зачем

Встроенных профилей `config/llm.toml` недостаточно: один шлюз (OpenCode Zen,
OpenRouter, vLLM) отдаёт модели разных семейств с разными протоколами и разной
ценой. Пользователю нужен свой endpoint и свой ключ без правки конфигов сервера.

## Инварианты

1. **Ключ — только в памяти.** Он живёт в приватном поле `WorkspaceState._llm_keys`,
   уходит в `app.run_inputs.secrets` как `llm:<provider_id>` и очищается worker'ом
   после claim. В `app.user_llm_providers` ключа нет.
2. **Владение.** Все операции проверяют `user_id`; чужой провайдер невидим и
   неисполним.
3. **Протокол — закрытый набор.** `openai_chat`, `openai_responses`, `anthropic`,
   `ollama`. Имя бренда не угадывается: пользователь выбирает протокол.
4. **URL валидируется.** `http`/`https` без `userinfo`/fragment; локальные и
   приватные адреса запрещены, пока пользователь явно не разрешит приватную сеть
   (локальная модель). DNS-rebinding остаётся остаточным риском.
5. **Модель подтверждается сервером.** `modes.model` имеет вид
   `provider_id:model`; идентификатор проверяется по формату, владелец — по БД.
   Для пользовательского провайдера модель обязательна.
6. **Кэш графов учитывает выбор и не заменяет разрешение.** Ключ кэша —
   `(agent, user, provider, model, revision, hash(key), поколение привязки,
   отпечаток capability модели)`; смена окна контекста/уровней reasoning
   пересобирает middleware-пороги;
   смена middleware-зависимостей реестра (`bind_middleware_deps`) сдвигает
   поколение и пересобирает граф, поэтому per-user кэш не выдаёт стек,
   собранный под старые зависимости. Пользовательский ключ
   отключает общий кэш моделей. Инвалидация каталога действует только в процессе,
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

## Слои

| Слой | Где | Что делает |
|---|---|---|
| Домен | `src/domain/llm_provider.py` | `UserLLMProvider`, протоколы, URL-валидация |
| DTO | `src/application/llm/dto.py` | команды, `UserLLMProviderView`, `ModelOptionView` |
| Порты | `src/application/llm/ports.py` | репозиторий, проверка ключа и каталог `/models` |
| Сценарий | `src/application/llm/service.py` | add/list/delete/enable, каталог моделей, probe |
| Серверный каталог | `src/application/llm/server_catalog.py` | кэш `/models` на ttl и модель по умолчанию |
| Хранилище | `src/infrastructure/persistence/llm/llm_provider_*.py` | память/PostgreSQL, без секретов |
| Клиенты | `src/infrastructure/llm/user_models.py`, `src/infrastructure/llm/model_catalog.py` | `ChatOpenAI`, `ChatAnthropic`, `ChatOllama`; `GET /models` с разбором capability-метаданных |
| Capability | `src/infrastructure/llm/capability_resolver.py` | адаптер `ReasoningCapabilityService` для каталога и приёма хода; manual > live > profile |
| Куратор памяти | `src/infrastructure/agent_runtime/memory_curator.py` | `RegistryMemoryCuratorAgent`: эфемерный вызов скрытого `memory_curator` через `AgentRegistry`, structured output `CuratorDecision` |
| Агенты | `src/bootstrap/agents/user_agents.py` | выбор модели и кэш графов |
| UI | `src/ui_reflex/workspace/sections/settings.py`, `src/ui_reflex/workspace/components/settings.py` | настройки провайдеров и ключей |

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
  предлагает только реальные уровни reasoning выбранной модели. HTTP-клиенты
  каталога и probe (`user_models.py`) идут через `http_factory`
  (`single_shot`/`guarded`, `trust_env=False`, без ретраев): проверка ключа —
  ровно один запрос.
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

- Таблица `app.user_llm_providers`; удаляется вместе с аккаунтом.
- Ключ проверяется `GET /models` (Anthropic — свой заголовок, Ollama — `/api/tags`);
  `404` означает «проверка невозможна», а не «ключ неверный».
- Запуск с выключенным, удалённым или чужим провайдером завершается типизированной
  ошибкой, без молчаливой подмены модели; проверка выполняется и при промахе, и при
  попадании в кэш графов, и перед публикацией только что собранного графа. Поэтому
  HITL-resume, взявший провайдера из записи запуска, тоже получает отказ, а не
  старый граф.
- Отзыв вступает в силу в любом процессе, включая сборку, начатую до него: цена —
  одно чтение провайдера по первичному ключу на обращение, без межпроцессной шины
  событий.
