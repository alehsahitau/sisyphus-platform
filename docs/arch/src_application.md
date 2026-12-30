# src/application — контракты: события, статусы и ошибки

> Слой `application`. Контракт зависимостей — allowlist: разрешены только
> стандартная библиотека, `src.domain` и `src.application`. Любые внешние
> пакеты (pydantic, httpx, langchain_core и т. п.) и импорты `agent_core`,
> `bootstrap`, `infrastructure`, UI-фреймворков запрещены, включая импорты под
> `TYPE_CHECKING` и динамические `import_module`/`__import__` с константным
> именем. Проверка —
> `tests/contract/test_clean_architecture_contracts.py::test_application_layer_imports_only_stdlib_domain_and_application`
> и `test_layer_allowlist_rejects_pydantic_and_foreign_imports`.

Пакет задаёт единственный стабильный контракт между рантаймом и UI:
`EventEnvelope` + `EventKind` + `RunStatus` и типизированные `ApplicationError`.
UI (Reflex) не разбирает `AIMessageChunk`, `state['todos']` или `interrupt()`-payload.

## Раскладка пакета

Возможности собираются в самодостаточные пакеты: `memory_workspace/`,
`user_skills/`, `skill_curator/`, `runs/`, `approvals/`, `autonomy/`, `spend/`,
`speculative_fork/`, `triggers/`, `conversations/`, `identity/`, `mcp/`,
`llm/`, `search/`, `secrets/`, `goals/`, `notifications/`, `screening/`,
`speech/`, `support/`, `tasks/`, `research_tasks/` и `shared/`.

`autonomy/` — режимы пользователя и авто-резолв не-P0 HITL (детерминированная
политика P0/allowlist, настройки режима, `AutonomyHitlService` после паузы);
`spend/` — owner-scoped справочная сводка расходов по `app.run_metrics` без
enforcement лимитов. `skill_curator/` — предложения куратора пользовательских
скиллов и auto-mode; `speculative_fork/` — совет ветвления, спекулятивные
ветки и reverse-арбитраж; `triggers/` — пользовательские cron/interval/event
триггеры и диспетчеризация в durable run. Детали —
[decision_models](./decision_models.md), [src_application_memory](./src_application_memory.md),
[src_application_triggers](./src_application_triggers.md),
[src_application_runs](./src_application_runs.md).
Внутри пакета — `dto.py`, `ports.py` и сценарии; capability-модули
импортируются напрямую (`src.application.runs.coordinator`,
`src.application.conversations.queries`). Плоские `dto/`, `ports/` и
`use_cases/` удалены полностью: внешних потребителей у них нет, а совместимые
реэкспорты порождали циклы через пакетные `__init__`. Канонический путь —
модуль возможности. Сквозные контракты
(события запуска, `Selection*`, `SubmitTurnCommand`, `RunRequest`,
`RuntimeStatus`) живут в `shared/dto.py`; `shared/ports.py` держит порт
исполнения и кэш графов, `shared/operations.py` — журнал write-операций,
`shared/query_limits.py` — общие границы страниц. Пакетные `__init__.py`
capability не тянут реализации, чтобы не создавать циклы.

Два пакета вынесены в отдельные контуры со своими каноническими документами:
`screening/` (контракт вероятностного pre-filter вызовов, порты и сервис
воздержания) — [screening](./screening.md); `support/` (справка через
`DocsCatalogPort`/`UserDocsService` и read-only диагностика запуска) —
[src_application_support](./src_application_support.md). Файловая память,
inbox, куратор и пользовательские скиллы (`memory_workspace/`, `user_skills/`)
описаны в [src_application_memory](./src_application_memory.md).

`speech/` — порт `SpeechTranscriptionPort` (`transcribe`) и прикладной фасад
`SpeechTranscriptionService` (`max_audio_bytes` + `transcribe`) для локального
голосового ввода: HTTP-граница получает лимит и распознавание, не читая
настройки инфраструктурного `WhisperTranscriber`.

`secrets/` — Secret Vault: `UserSecretsService` (владелец, шифрование,
`resolve_ref`/`resolve_for_binding` с проверкой egress и отзыва,
`refs_for_user`/`revoke_by_binding`), непрозрачный `RunSecretRef` и
`run_context.py` (`RunSecretAccess` в `ContextVar` для снимка `secret_refs`
запуска, восстановление previous-value без `reset(token)`). Детали хранения и
KEK — [security](./security.md#secret-vault),
[src_infrastructure_persistence](./src_infrastructure_persistence.md).

Файловый I/O не живёт в `application`: `UserDocsService` (`support/docs.py`)
работает через порт `DocsCatalogPort`, а дисковый адаптер `FileDocsCatalog`
находится в `src/infrastructure/support/user_docs.py` и собирается контейнером
как поле `user_docs_service`. Контракт
`tests/contract/test_application_no_file_io.py` запрещает в `src/application`
прямые `open`, `Path.read_text`/`write_text`/`rglob`/`stat` и импорт `tomllib`
без исключений. Каталог подписей устанавливает точка входа через
`src.infrastructure.config.i18n_files.install_catalog_files` до первого
`resolve`.

Повторяемые пределы живут рядом с владельцем и объявляются один раз:
`shared/query_limits.py` — страницы чтения, `approvals/limits.py` — вход
предложения (правка и обоснование — совпадают со схемой инструмента) и
`MAX_DECISION_COMMENT_CHARS` для HITL-решения. Contract-тест
`tests/contract/test_shared_limits.py` запрещает вторую копию объявления.

`shared/envelope.py` — канонический ACI-envelope инструментов: `ENVELOPE_KEYS`,
`ERROR_ENVELOPE_KEYS` (добавляет `message` только у отказа) и `build_envelope`.
Им собирают ответ `bootstrap/tools/tool_envelope.py` и
`shared/operations.py::operation_error`; `agent_core/mcp/tools.py` повторяет ту
же форму в строковом протоколе, потому что `agent_core` не импортирует
`application`.

## Конверт события

| Поле | Смысл |
|---|---|
| `schema_version` | Версия схемы (сейчас `1`); несовпадение — явная ошибка |
| `event_id` | Уникальный id события: дедупликация на клиенте |
| `run_id` | Запуск, которому принадлежит последовательность |
| `conversation_id` | Пользовательский разговор (не `thread_id` графа) |
| `seq` | Монотонный номер внутри `run_id`, начиная с 0 |
| `kind` | Тип из закрытого каталога `EventKind` |
| `payload` | JSON-совместимые данные; классы и запреты — [security](./security.md#классы-данных-событий) |

Инварианты: `seq` строго возрастает; дубликат отбрасывается по
`event_id`/`seq`; разрыв требует повторного чтения диапазона или снимка;
exactly-once не заявляется — для side effects нужна серверная идемпотентность.

## Каталог `EventKind` (v1)

Закрытый каталог объявлен в `src/application/events.py`; второй копии схемы
нет. Состав, producer,
consumer, payload, условия эмиссии, признак `implemented`/`reserved` и
privacy-класс для каждого `kind` — в [reference/events](../reference/events.md).

Правило совместимости: **добавлять можно, переименовывать и удалять — нельзя**.
Новый `kind` — осознанное изменение контракта; `reserved` не значит «уже
эмитится», а `implemented` подтверждён тестами из reference.

Семейство `tool.*` собирается только в `src/application/tool_events.py` по
allowlist: `tool.start/result/error` не содержат аргументов, вывода, URL и
текстов страниц. `tool.detail` — отдельное событие с маскированными превью и
лимитами; для HITL-инструментов оно не эмитится. `delegation.*` — legacy
семейство удалённого синхронного делегирования: новые запуски его не эмитят,
UI читает старые журналы; описание задания в payload не входило.

Форма payload каждого `kind` объявлена `TypedDict` и реестром `PAYLOAD_TYPES`
(`payload_type_for`), объединение `EventPayload` — общий контракт
producer/consumer. На границе сериализации `EventEnvelope.payload` остаётся
JSON-совместимым словарём; потребитель сужает его к схеме своего `kind`.

## Статусы `RunStatus`

`accepted`, `running`, `awaiting_decision`, `completed`, `degraded`, `failed`,
`cancelled`, `interrupted`.

- `awaiting_decision` — пауза HITL, run не завершён; lease снимается.
- `degraded` — граф завершился штатно, но предохранитель оборвал работу
  (лимит вызовов, мягкий бюджет, незавершённый side effect). UI показывает
  «ответ мог быть усечён» с причиной.
- `failed` обязательно несёт `payload['error'] = {'code', 'message'}`.

## Типизированные ошибки

| Класс | `code` | `http_status` | Когда |
|---|---|---|---|
| `UnauthenticatedError` | `unauthenticated` | 401 | Нет principal / сессия истекла |
| `ForbiddenError` | `forbidden` | 403 | Роль без доступа (ACL) |
| `NotFoundError` | `not_found` | 404 | Агент/тред/предложение не найдены |
| `VersionConflictError` | `version_conflict` | 409 | Optimistic locking не сошёлся |
| `AlreadyResolvedError` | `already_resolved` | 409 | Повторное решение по предложению |
| `IdempotencyConflictError` | `idempotency_conflict` | 409 | Тот же `idempotency_key` с другим содержимым команды |
| `BusyError` | `busy` | 409 | Ресурс занят другим run |
| `TooManyAttemptsError` | `too_many_attempts` | 429 | Исчерпан лимит попыток входа |
| `InvalidCommandError` | `invalid_command` | 422 | Некорректный ввод/команда |
| `ProviderUnavailableError` | `provider_unavailable` | 503 | LLM/инструмент недоступен |
| `RunExecutionUnavailableError` | `run_execution_unavailable` | 503 | Нет PostgreSQL/worker: ход не принимается |
| `MCPUnavailableError` | `mcp_unavailable` | 503 | Пользовательский MCP-сервер недоступен |
| `RecursionLimitError` | `recursion_limit_exceeded` | 500 | Сработал предохранитель шагов графа, частичного текста нет |
| `InternalApplicationError` | `internal` | 500 | Непредвиденный сбой |

`code` — часть контракта; переиспользовать один код для разных сценариев нельзя.
`message` не содержит PII, путей, SQL и секретов; `details` — машинные данные,
не текст для человека; traceback остаётся в логах/трейсах.

Закрытые реестры машинных кодов: иерархия `ApplicationError`,
`SPEECH_REJECTED_CODES` (`unsupported_audio`, `too_large`, `too_long`,
`empty_audio`, `empty_transcript`), `RUN_TERMINAL_ERROR_CODES`
(`src/application/events.py`), `API_BOUNDARY_ERROR_CODES` (`src/application/errors.py`),
`ERROR_CODES`/`TOOL_ERROR_CODE_ALIASES` (`src/application/tool_events.py`).
Их объединение обязано иметь `errors.<code>` в каталоге i18n; проверяют
`I18nConfig` и `tests/contract/test_error_codes_catalog.py`. Машинные причины
`ProviderUnavailableError.details['reason']` задаёт
`PROVIDER_UNAVAILABLE_REASONS` (`src/infrastructure/agent_runtime/stream_helpers.py`);
UI переводит их через `error_reasons.provider_unavailable_<reason>`. Проверка
ключа провайдера (`probe_user_provider`) возвращает машинную причину
(`answered`, `missing_key`, `invalid_key`, `request_failed`,
`connection_failed`, `models_unavailable`), а не готовый текст для человека.

## Очередь сообщений запуска

`EnqueueRunMessageUseCase` принимает сообщение только для активного запуска из
публичного набора `QUEUEABLE_RUN_STATUSES` (`running`/`awaiting_decision`),
проверяет владельца, лимит трёх сообщений и длину текста. Постановка строки в
`app.run_messages` и запись хода в историю с тем же `message_id` — одна
операция порта: `fingerprint` нормализованного текста и повтор
`idempotency_key` проверяются до статуса и лимита, поэтому повтор возвращает уже
сохранённое сообщение даже при полной очереди или закрытом запуске, а тот же
ключ с другим текстом даёт `IdempotencyConflictError`. Лимит проверяется в той
же операции под advisory lock (`run_id`, затем `user_id`), иначе две
параллельные постановки проходили бы предел; сбой записи истории откатывает и
сообщение очереди. `RequestSteerUseCase` выставляет durable-флаг только для
`running`; `ListRunQueueQuery` отдаёт очередь владельцу. Доставка в граф, снятие
флага и поведение на HITL-resume — задача worker'а и middleware; механика —
[src_application_runs](./src_application_runs.md).

## Как формируются

- Валидация команды и ACL — в use case **до** старта исполнения. `execute` —
  асинхронный генератор, поэтому исключение вылетает на первом `__anext__`;
  UI/HTTP-граница обязана итерировать внутри `try`.
- Сбой рантайма — не исключение, а `run.terminal{status: failed, error: {...}}`.
- `translate_selection_error()`: `UnknownAgentError → NotFoundError`,
  `AgentAccessDeniedError → ForbiddenError`, `ValueError → InvalidCommandError`,
  остальное → `InternalApplicationError`.
- `GraphInterrupt`, `GraphDrained`, `GraphBubbleUp` не переводятся в «внутренний
  сбой»: порт оформляет их событиями, а если всплыли — use case пробрасывает.

Таблица, а не `except`, потому что `application` не имеет права импортировать
`agent_core`; сопоставление идёт по имени класса. При появлении общего пакета
ошибок таблица заменяется прямыми `except` без изменения `code`.

## Разделение ответственности

| Компонент | Кто формирует |
|---|---|
| `RuntimeEvent` | Адаптер рантайма (`RegistryRunExecutor`), ещё без `seq`/`event_id` |
| `EventEnvelope` | `AcceptTurnUseCase` (приём), worker/executor через `EventFactory`: ids, `seq`, `conversation_id` |
| Рендер | Редуктор `src.ui_reflex.projection.chat`; UI-адаптер (`src/ui_reflex/projection/`) |

## Удаление данных

`DeleteAccountUseCase` сначала пишет `user_id` и время во внешний
`DeletionLedgerPort` (append-only реестр вне восстанавливаемого окна БД),
затем вызывает `AccountDataPort`, который удаляет все прикладные таблицы
пользователя. Сбой реестра — `DeletionLedgerError` и отказ до мутаций: иначе
restore бэкапа вернул бы PII, а replay не нашёл бы аккаунт. Сценарий
проверяет владельца (`actor_user_id`), требует durable-хранилище
(`AccountDataPort.durable`) и идемпотентен. Без PostgreSQL сценарий отказывает
`DeletionUnavailableError` до мутаций: in-memory адаптеры не освобождают
данные, поэтому сообщать об успехе нельзя. PostgreSQL-адаптер удаляет данные
одной транзакцией; порядок таблиц описан в
`identity/account_data_postgres.py`.

## Тесты

- `tests/unit/application/test_accept_turn.py` — приём запуска и входа,
  идемпотентность, типизированные отказы (поля → `InvalidCommandError`, ACL →
  `ForbiddenError`, неизвестный агент → `NotFoundError`) и отказ вне `worker`;
- `tests/unit/application/test_worker.py` — `seq` и порядок событий, дельты,
  терминальный статус исполнителя;
- `tests/unit/ui_reflex/test_projection.py` — рендер дельт/финала/todos/ошибок.
