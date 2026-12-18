# История разговоров: state, snapshot и курсорная пагинация (`src/application/conversations/`)

> Чтение разговора для UI, CLI и live-sync. Запись остаётся в
> `ConversationRepositoryPort`; чтение state/snapshot/list идёт через
> `ConversationReadModelPort` (CQRS-слой), а не через агрегат записи.

```text
src/application/conversations/
├── dto.py          # ConversationRecord/MessageRecord, RunRef, ConversationState, Summary, MessagePage
├── ports.py        # ConversationRepositoryPort + read-модель, share/feedback-порты
├── read_models.py  # ConversationSnapshot: согласованные части открытия
├── queries.py      # ListConversationSummariesQuery, GetConversationMessagesQuery
├── state.py        # GetConversationStateQuery
└── snapshot.py     # GetConversationSnapshotQuery
```

## `ConversationState`

Композитное состояние для периодического опроса (контракт live-sync):

- `message_seq` — `MAX(app.messages.seq)`, `0` при пустой истории;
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
- `deleted` — всегда `false` в успешном ответе.

`GetConversationStateQuery` проверяет непустые идентификаторы и маппит `None`
read-модели в `NotFoundError`. Чужой, отсутствующий и tombstone-разговор
неразличимы: HTTP-граница отвечает единым `404 not_found`.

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
курсор следующей страницы без отдельного `COUNT`:

- без `before_seq` — последняя страница;
- с `before_seq` — строго старшие сообщения (`seq < before_seq`), порядок всегда
  по возрастанию `seq`, страницы не пересекаются;
- чужой/неизвестный/tombstone → `NotFoundError` (не `ForbiddenError`);
- `before_seq < 0` или `limit` вне `1..200` → `InvalidCommandError` с
  `details.reason = 'invalid_pagination'`.

`ConversationRepositoryPort.list_messages_before` реализует строгий курсор в
PostgreSQL и in-memory двойнике.

## Список разговоров

`ListConversationSummariesQuery` + `ConversationReadModelPort.list_conversations`
отдают строки с `last_message_seq` одним SQL (`LEFT JOIN LATERAL MAX(seq)`), без
N+1. Список ограничен `MAX_CONVERSATION_PAGE` (200); полная пагинация списка —
отдельное расширение.

`app.conversations.conversation_kind` отделяет обычный `chat` от скрытого
`research`. Все пользовательские чтения (`list_for_user`, `get`,
`list_conversations`, `read_state`, `read_snapshot`), ссылки и удаление
фильтруют `chat`; скрытый разговор доступен только владельцу задачи через
`GetResearchTaskResultQuery`.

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
- `tests/unit/infrastructure/test_conversation_read_model.py` (режим транзакции и
  in-memory семантика);
- `tests/integration/test_postgres_conversation_read_api.py` (живой PostgreSQL:
  пагинация, снимок, state, ACL);
- `tests/unit/application/test_feedback.py` (ACL, best-effort аннотация,
  allowlist аргументов).
