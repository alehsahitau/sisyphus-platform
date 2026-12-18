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
   `(agent, user, provider, model, revision, hash(key), поколение привязки)`;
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
7. **Глобальный флаг — гейт исполнения.** `[user_providers].enabled = false`
   блокирует не только `add`, но и исполнение уже сохранённых провайдеров и их
   модели в каталоге; селектор получает флаг из composition root.

## Слои

| Слой | Где | Что делает |
|---|---|---|
| Домен | `src/domain/llm_provider.py` | `UserLLMProvider`, протоколы, URL-валидация |
| DTO | `src/application/llm/dto.py` | команды, `UserLLMProviderView`, `ModelOptionView` |
| Порты | `src/application/llm/ports.py` | репозиторий, проверка ключа и каталог `/models` |
| Сценарий | `src/application/llm/service.py` | add/list/delete/enable, каталог моделей, probe |
| Серверный каталог | `src/application/llm/server_catalog.py` | кэш `/models` на ttl и модель по умолчанию |
| Хранилище | `src/infrastructure/persistence/llm/llm_provider_*.py` | память/PostgreSQL, без секретов |
| Клиенты | `src/infrastructure/llm/user_models.py`, `src/infrastructure/llm/model_catalog.py` | `ChatOpenAI`, `ChatAnthropic`, `ChatOllama`; `GET /models` |
| Извлечение памяти | `src/infrastructure/llm/memory_extraction.py` | `LLMMemoryExtractor`: structured output, Pydantic-схемы ответа и prompt по `DEFAULT_SLOT_REGISTRY` |
| Агенты | `src/bootstrap/agents/user_agents.py` | выбор модели и кэш графов |
| UI | `src/ui_reflex/workspace/sections/settings.py`, `src/ui_reflex/workspace/components/settings.py` | настройки провайдеров и ключей |

### Извлечение памяти

Порт `MemoryExtractorPort`, `ExtractedMemory` и детерминированный baseline
`DeterministicMemoryExtractor` живут в `src/application/memory/extraction.py`;
LLM-адаптер `LLMMemoryExtractor`, Pydantic-модели ответа (`_LLMResult`/
`_LLMCandidate`) и системный prompt — в `src/infrastructure/llm/memory_extraction.py`.
Допустимые слоты и описание для prompt строятся из `DEFAULT_SLOT_REGISTRY`
(`src/domain/memory.py`), а не из ручной копии: неизвестный `slot_key` из ответа
модели отбрасывается, при сбое или пустом ответе возвращается результат
deterministic fallback. Сборка адаптера по флагу `llm_extractor_enabled` живёт
в composition root (`src/bootstrap/factories/assembly.py::_memory_extractor`),
memory-worker проверяет доступность провайдера для `LLMMemoryExtractor` при
старте. Тесты — `tests/unit/test_memory_jobs.py`,
`tests/unit/test_memory_slot_sources.py`,
`tests/unit/bootstrap/test_memory_extractor_wiring.py`,
`tests/unit/test_memory_worker_entrypoint.py`.

## Серверный провайдер по умолчанию

Стенд может задать одного OpenAI-совместимого провайдера, доступного всем:
`LLM_SERVER_PROVIDER__*` (`enabled`, `label`, `base_url`, `model`, `api_key`,
`headers`, `user_agent`).
`LLMConfig` публикует его как обычный профиль `server`, поэтому чат собирает
модель по паре `server:<model>` тем же путём, что и пользовательские провайдеры.

- Каталог моделей — `GET {base_url}/models` в контракте OpenAI (`data[].id`).
  Его читает `OpenAIModelCatalog`, кэширует `ServerProviderCatalog` на
  `models_ttl_sec`; отказ провайдера не ломает селектор — показывается модель
  по умолчанию.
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
