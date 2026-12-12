# src/application — контракты: события, статусы и ошибки

> Слой `application`. Зависимости — только стандартная библиотека. Импорт
> LangChain/LangGraph, `agent_core`, `bootstrap`, `infrastructure` и UI-фреймворков
> запрещён (`tests/contract`).

Пакет задаёт единственный стабильный контракт между рантаймом и UI:
`EventEnvelope` + `EventKind` + `RunStatus` и типизированные `ApplicationError`.
UI (Reflex) не разбирает `AIMessageChunk`, `state['todos']` или `interrupt()`-payload.

## Раскладка пакета

Возможности собираются в самодостаточные пакеты: `memory/`, `runs/`,
`approvals/`, `conversations/`, `identity/`, `mcp/`, `llm/`, `search/`,
`goals/`, `notifications/`, `tasks/`, `support/` и `shared/`.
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

Повторяемые пределы живут рядом с владельцем и объявляются один раз:
`shared/query_limits.py` — страницы чтения, `approvals/limits.py` — вход
предложения (правка и обоснование — совпадают со схемой инструмента).
Contract-тест `tests/contract/test_shared_limits.py` запрещает вторую копию
объявления.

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

Закрытый каталог объявлен в `src/application/events.py`. Состав, producer,
consumer, payload, условия эмиссии, признак `implemented`/`reserved` и
privacy-класс для каждого `kind` — в [reference/events](../reference/events.md).

Правило совместимости: **добавлять можно, переименовывать и удалять — нельзя**.
Новый `kind` — осознанное изменение контракта; `reserved` не значит «уже
эмитится», а `implemented` подтверждён тестами из reference.

Семейство `tool.*` собирается только в `src/application/tool_events.py` по
allowlist: `tool.start/result/error` не содержат аргументов, вывода, URL и
текстов страниц. `tool.detail` — отдельное событие с маскированными превью и
лимитами; для HITL-инструментов оно не эмитится. `delegation.*` отделяет
субагента от инструмента и не передаёт описание задания.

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

## Очередь сообщений запуска

`EnqueueRunMessageUseCase` принимает сообщение только для активного запуска
(`running`/`awaiting_decision`), проверяет владельца, лимит трёх сообщений и
длину текста; строка идёт в `app.run_messages`, а ход — в историю с тем же
`message_id` (поэтому повтор доставки не создаёт второй пузырь). Лимит
проверяется в одной операции со вставкой (advisory lock по `run_id`), иначе две
параллельные постановки проходили бы предел; повтор `idempotency_key` сильнее
лимита и возвращает уже сохранённое сообщение даже при полной очереди.
`RequestSteerUseCase` выставляет durable-флаг только для `running`;
`ListRunQueueQuery` отдаёт очередь владельцу. Доставка в граф, снятие флага и
поведение на HITL-resume — задача worker'а и middleware; механика —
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
| Рендер | UI-адаптер (`src/ui_reflex/projection/`) |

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
