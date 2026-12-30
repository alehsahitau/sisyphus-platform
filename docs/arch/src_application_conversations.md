# История разговоров: state, snapshot и курсорная пагинация (`src/application/conversations/`)

> Чтение разговора для UI, CLI и live-sync. Запись остаётся в
> `ConversationRepositoryPort`; чтение state/snapshot/list идёт через
> `ConversationReadModelPort` (CQRS-слой), а не через агрегат записи.

```text
src/application/conversations/
├── dto.py          # ConversationRecord/MessageRecord, SessionSearchHit, ConversationForkView/Record, RunRef, State, Summary, Page
├── visibility.py   # HIDDEN_CONVERSATION_KINDS, BACKGROUND/SYSTEM_ORIGIN классы, conversation_kind_for
├── ports.py        # ConversationRepositoryPort + read-модель (включая поиск по названию), share/feedback/fork-порты
├── read_models.py  # ConversationSnapshot: согласованные части открытия, включая fork
├── queries.py      # ListConversationSummariesQuery, GetConversationMessagesQuery, GetConversationPageQuery
├── search.py       # SessionSearchService: read-only поиск разговоров по названию
├── fork.py         # чистые правила ветки: excerpt, normalize контекста, fingerprint, modes
├── fork_queries.py # GetForkContextQuery для seed контекста ветки
├── state.py        # GetConversationStateQuery
└── snapshot.py     # GetConversationSnapshotQuery
```

## `ConversationState`

Композитное состояние для периодического опроса (контракт live-sync):

- `message_seq` — `MAX(app.messages.seq)` видимой истории (`0` при пустой);
  служебный вход системного запуска (`metadata.origin='subagent_followup'`) не
  входит в видимую историю и её курсоры;
- `updated_at` — `app.conversations.updated_at`; статус run его не двигает, поэтому
  состояние содержит и `active_run`/`latest_run`, и позицию истории;
- `active_run` — `accepted|running|awaiting_decision`; `awaiting_decision` входит
  в активные статусы, иначе паузу HITL нельзя отличить от завершения;
  `RunRef` содержит `run_id`, `status` и `last_seq` — позицию журнала, нужную
  дешёвому precheck view-курсора (`updated_at` запуска от дописывания события не
  меняется);
- `latest_run` — последний запуск в любом статусе, включая момент, когда
  `active_run is None`;
- `pending_proposal_ids` — только `pending`-предложения активного запуска в
  порядке `action_index, proposal_id`;
- `queue_count` — только `queued` сообщения активного запуска (`0` без него);
- `background_tasks_active` — число активных фоновых задач разговора;
- `background_tasks_undelivered` — число терминальных доставляемых исходов
  (`succeeded`/`failed`/`expired`), ещё не подтверждённых доставкой;
- `background_tasks_revision` — непрозрачная ревизия набора задач для
  ETag/view-курсора и остановки polling карточек;
- `deleted` — всегда `false` в успешном ответе.

`GetConversationStateQuery` проверяет непустые идентификаторы и маппит `None`
read-модели в `NotFoundError`. Чужой, отсутствующий и tombstone-разговор
неразличимы: HTTP-граница отвечает единым `404 not_found`.

## Metadata сообщения и `ConversationSnapshot`

`MessageRecord` несёт `metadata` (`app.messages.metadata` JSONB) с валидными
`citations` (`{kind, ref, status}`, дедуп и предел 8); `MessageRecord.citations`
разбирает и проверяет записи через `application/citations.py`, отбрасывая
битые без исключения. `metadata` сохраняется атомарно с сообщением:
`record_final_reply`/`record_assistant_message` принимают `citations`, а worker
собирает их из последнего `message.final` текущей попытки/потока перед
финалом. Служебный вход системного продолжения несёт
`metadata.origin='subagent_followup'`: он хранится для дедупликации, но не
задаёт заголовок разговора и скрыт из пользовательских чтений сообщений,
шаринга, fork/rewrite и обоих кураторов; ответ ассистента остаётся видимым.
Публичная wire-модель добавляет `citations` в сообщение только при непустом
списке; share-страница показывает только роль/текст/оговорку сообщений и не
раскрывает metadata/citations. Детали источника для Evidence Drawer отдаёт
owner-scoped `GetCitationDetailQuery` (контракт —
[src_application_citations](./src_application_citations.md)).

## `ConversationSnapshot`

`GetConversationSnapshotQuery` открывает разговор одной транзакцией
`REPEATABLE READ READ ONLY` (`PostgresConversationReadModel.read_snapshot`).
Внутри одного MVCC-снимка читаются метаданные, страница истории, active/latest
run, журнал активного запуска, pending-предложения и размер очереди. Поэтому
TUI/CLI не увидит ответ без запуска или запуск без ответа.

- `messages` — последняя страница (`message_limit + 1` для `has_more`);
- `next_before_seq` — `seq` самого старого сообщения страницы, если есть более
  старая страница, иначе `null`;
- `events` — только журнал активного запуска (`after_seq`/`event_limit`);
- `next_seq` — `seq` последнего отданного события либо `after_seq`;
- валидация: `1..200` сообщений, `0..1000` событий, `after_seq >= -1`.

## Курсорная пагинация истории

`GetConversationMessagesQuery` читает `limit + 1`, чтобы отдать `has_more` и
курсор следующей страницы без отдельного `COUNT`; скрытые сообщения
отфильтрованы в SQL/in-memory до пагинации, поэтому `next_before_seq` и
`message_seq` считаются по видимым строкам:

- без `before_seq` — последняя страница;
- с `before_seq` — строго старшие сообщения (`seq < before_seq`), порядок всегда
  по возрастанию `seq`, страницы не пересекаются;
- чужой/неизвестный/tombstone → `NotFoundError` (не `ForbiddenError`);
- `before_seq < 0` или `limit` вне `1..200` → `InvalidCommandError` с
  `details.reason = 'invalid_pagination'`.

`ConversationRepositoryPort.list_messages_before` реализует строгий курсор в
PostgreSQL и in-memory двойнике.

## Ветка разговора (fork)

`StartForkedTurnUseCase` (`application/runs/fork_turn.py`) принимает первый ход
новой ветки лениво, только по `send` из UI:

- `source_conversation_id` и `source_run_id` проверяются по владельцу; cut-off —
  финальный `assistant`-ответ этого запуска, контекст — все сообщения источника
  до `cutoff.seq`, нормализованные в пары `(user|assistant, content)` без
  рассуждений, инструментов, HITL и квитанций (`normalize_fork_context`);
- новый `conversation_id`/`thread_id` генерирует сервер; клиент их не присылает;
- в одной транзакции приёма пишутся запуск, `app.run_inputs`, сообщение
  пользователя, запись `app.conversation_forks` и запись `app.messages`; сбой
  любой записи откатывает все;
- повтор `(source_conversation_id, idempotency_key)` возвращает существующий
  запуск после сверки `command_fingerprint`, а тот же ключ с другой командой
  даёт `IdempotencyConflictError` (409); конкурентные повторы сериализуются
  advisory lock;
- `source_title` и `source_excerpt` (≤280 символов) питают карточку ветки;
  идентификаторы источника в `ConversationForkView` не отдаются;
- `GetConversationPageQuery` и `ConversationSnapshot` несут `fork`, а
  `GetForkContextQuery` отдаёт снимок исполнителю только владельцу ветки
  (`actor_user_id` сверяется с `ConversationRecord.user_id`, чужой id даёт
  `ForbiddenError`): `RegistryRunExecutor` на первом не-resume запуске с пустым
  checkpoint подаёт сообщения ветки перед новым prompt; при непустом checkpoint,
  ошибке чтения или resume seed не применяется;
- `rewrite_last=True` переписывает последнюю реплику пользователя: cut-off —
  сама эта реплика, контекст — все сообщения строго до её `seq`, выдержка —
  старый текст пользователя; снимок читается под transaction-level
  advisory-lock исходного разговора (порядок `user_id` → `conversation_id`,
  как у `accept_with_input`), поэтому конкурентный ход в источник не создаёт
  ветку от устаревшей последней реплики; проверки цели, статуса run и ownership
  описаны в `src_application_runs.md`.

## Список разговоров

`ListConversationSummariesQuery` + `ConversationReadModelPort.list_conversations`
отдают строки с `last_message_seq` одним SQL (`LEFT JOIN LATERAL MAX(seq)`), без
N+1. Список ограничен `MAX_CONVERSATION_PAGE` (200); полная пагинация списка —
отдельное расширение.

`app.conversations.conversation_kind` отделяет обычный `chat` от скрытых
`research` и `subagent` (`HIDDEN_CONVERSATION_KINDS` в
`application/conversations/visibility.py`). Все пользовательские чтения
(`list_for_user`, `get`, `list_conversations`, `read_state`, `read_snapshot`),
ссылки, fork/rewrite и удаление фильтруют `chat`; скрытый разговор доступен
только серверному сценарию задачи (research — через
`GetResearchTaskResultQuery`, subagent — через `app.subagent_tasks`).
Единственное исключение — отдельный поиск по названию
(`search_conversations_by_title`): он намеренно охватывает белый список `chat`
и `research` владельца, но исключает `subagent` и скрытые спекулятивные ветки.
`conversation_kind_for(execution_class)` — единственная точка выбора вида при
приёме и финализации: `subagent` → скрытый `subagent`, `research` →
`research`, `subagent_followup` и остальные → `chat`.

## Спекулятивные ветки

`speculative_fork` создаёт две скрытые ветки-разговора (`conversation_kind='chat'`),
`fork_groups.kind='speculative'` и ветки в `app.fork_group_branches`. До явного
`adopted_at` их `conversation_id` исключаются из `list_for_user`,
`list_conversations` и `search_conversations_by_title`; прямой
`GetConversationPageQuery`/`GetConversationMessagesQuery` по id продолжает
работать для владельца. `AdoptSpeculativeBranchUseCase` owner-scoped ставит
`adopted_at` идемпотентно, после чего ветка появляется в истории и поиске.
Запуски веток имеют `execution_class='speculative_fork'` и исключены из
`ListRunsQuery` и выборок кураторов/триггеров.

## Поиск разговоров по названию (`session_search`)

`SessionSearchService` (`search.py`) — read-only поиск только по заголовку
разговора, без чтения содержимого сообщений:

- `SessionSearchHit` содержит `conversation_id`, `title`, `updated_at` и
  `conversation_kind`; текста и цитат сообщений в DTO нет;
- `search(*, user_id, query, limit=5)` проверяет непустой `user_id`, обрезает
  `query` по краям (непустой, не длиннее 200 символов) и держит `limit` в
  `1..10`, иначе `InvalidCommandError`;
- спецсимволы LIKE (`\`, `%`, `_`) экранируются в `escape_like_pattern`, затем
  read-модель получает шаблон `%<экранированная подстрока>%`;
- `ConversationReadModelPort.search_conversations_by_title` выполняет
  owner-scoped SQL: `WHERE c.user_id = %s AND c.deleted_at IS NULL
  AND c.conversation_kind IN ('chat', 'research')
  AND NOT EXISTS (непринятая ветка fork_group_branches)
  AND c.title ILIKE %s ESCAPE '\'`,
  `ORDER BY c.updated_at DESC, c.conversation_id DESC LIMIT %s`. Чужие,
  мягко удалённые разговоры и скрытые спекулятивные ветки отсекаются в SQL;
- пустой кортеж означает «по названию не найдено», а не отсутствие диалогов;
- инструмент агента `session_search` (`bootstrap/tools/session_search_tool.py`)
  берёт `user_id` из `RunnableConfig.configurable`, возвращает envelope
  `data.hits` с `provenance.source='conversation_titles'` и
  `trust_level='untrusted_data'`; критичность `optional`, входит в
  `retryable_tools`, bundles `assistant` и `research_assistant`
  (support его не получает).

## Оценки ответов и внешняя аннотация

`RateAssistantMessageUseCase` проверяет владельца разговора и существование
ответа запуска, затем пишет/снимает оценку. Опциональные `annotator`
(`FeedbackAnnotationPort`) и `trace_lookup` (`RunTraceLookupPort`) подключает
composition root только при opt-in конфигурации Phoenix; use case передаёт
только `trace_id`, `run_id` и `rating` (без текста ответа и `user_id`).
Ожидание синхронное с коротким таймаутом адаптера — цена ограниченной задержки
UI вместо фоновой задачи, которая могла бы осиротеть; сбой lookup/аннотации
логируется `WARNING` и не меняет сохранённую оценку.

## Тесты

- `tests/unit/application/test_conversation_state.py`;
- `tests/unit/application/test_conversation_snapshot.py`;
- `tests/unit/application/test_conversation_messages.py`;
- `tests/unit/ui_reflex/test_projection_citations.py` — citations в `message.final`,
  истории и wire-DTO; `tests/unit/ui_reflex/test_share_citations.py` — share без
  citations; `tests/unit/application/test_citations.py` — детали источников;
- `tests/integration/test_postgres_message_metadata.py` — атомарная metadata
  финального ответа и снимок владельца на PostgreSQL;
- `tests/unit/application/test_session_search_service.py` (валидация,
  экранирование LIKE и границы лимита);
- `tests/unit/application/test_hidden_conversations.py` и
  `tests/unit/application/test_conversation_visibility.py` — скрытые
  `research`/`subagent`, служебный вход followup и A/B-владелец;
- `tests/contract/test_visibility_matrix.py` — явное решение для runtime-SQL с
  `conversation_kind`/`execution_class`;
- `tests/unit/infrastructure/test_conversation_read_model.py` (режим транзакции и
  in-memory семантика);
- `tests/unit/infrastructure/test_session_search_store.py` (SQL-контракт
  поиска и in-memory семантика);
- `tests/integration/test_postgres_conversation_read_api.py` (живой PostgreSQL:
  пагинация, снимок, state, ACL);
- `tests/integration/test_session_search.py` (живой PostgreSQL: owner-scoped
  поиск по заголовку, `chat`/`research`, удалённые и экранирование wildcard);
- `tests/unit/application/test_feedback.py` (ACL, best-effort аннотация,
  allowlist аргументов).
