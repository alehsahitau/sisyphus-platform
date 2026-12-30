# Прикладная персистентность: identity и история

> PostgreSQL-адаптеры `app.*` (in-memory реализации — только unit/contract-тесты;
> БД). Два независимых слоя хранения: прикладной (`app.*`) и LangGraph
> (`langgraph`), см. [persistence](../arch/src_agent_core_persistence.md).

## 1. Identity: пользователи и сессии

| Таблица | Содержимое | Инварианты |
|---|---|---|
| `app.users` | `user_id`, нормализованный `username`, `role`, onboarding, scrypt-хеш | UNIQUE username, CHECK роли/статуса |
| `app.sessions` | SHA-256 opaque-токена, `user_id`, TTL, `revoked_at` | PK session_id, каскад от users |
| `app.password_reset_tokens` | SHA-256 reset-токена, `user_id`, TTL, `used_at` | PK token_hash, каскад от users, CHECK `expires_at > created_at` |

`PostgresUserRepository` проверяет пароль без раскрытия хеша;
`PostgresSessionRepository` хранит только хеш токена. scrypt-хеширование
(`hash_password`, `verify_password`, `dummy_password_hash`) живёт в
`src/infrastructure/security/passwords.py`; вызовы scrypt в
`PostgresUserRepository` (`verify_password`, `burn_password_check`,
`register_user`, `create_user`) и в `PostgresPasswordResetRepository`
выполняются через `asyncio.to_thread`, чтобы CPU-bound расчёт не блокировал
event loop. Тестовые двойники — `tests/support/storage`. Bootstrap-пользователь
создаётся из `SISYPHUS_BOOTSTRAP_*`; публичная регистрация управляется
`RegistrationConfig` (`SISYPHUS_REGISTRATION_ENABLED`,
`SISYPHUS_REGISTRATION_ALLOW_PUBLIC`) и по умолчанию в prod выключена. Cookie
выдаёт HTTP-роут `auth_routes.py` как HttpOnly; состояние читает её из
handshake.
Production OIDC/BFF не выбран.

## 1a. Внешний реестр удалений

`persistence/identity/deletion_ledger.py` — append-only JSONL
(`deletions.jsonl`) в `SISYPHUS_DELETION_LEDGER_DIR` (по умолчанию
`deletions/`). Он нужен потому, что `app.deleted_users` лежит в той же БД, что
и данные: restore бэкапа или PITR возвращает и PII, и старый tombstone.

- `FileDeletionLedger.append` пишет строку `{"user_id", "deleted_at"}` через
  `O_APPEND|O_CREAT`, затем `fsync` файла и каталога (каталог — на POSIX);
  вызов уходит в `asyncio.to_thread`, чтобы не блокировать event loop.
- Ошибка файловой системы — `DeletionLedgerError`; `DeleteAccountUseCase`
  отказывает до удаления данных.
- Повторная запись допустима; `read_deletion_records` разбирает JSONL, а
  `unique_user_ids` дедуплицирует пользователей для replay.
- `scripts/db/replay_deletions.py` загружает dotenv-файлы стенда до чтения DSN
  (переменная процесса приоритетнее файла) и повторяет удаление через
  `PostgresAccountData.delete_user_data`; DSN только из `--dsn` или
  `REPLAY_DELETIONS_DATABASE_URL` (fallback на `DATABASE_URL` запрещён). Пул
  открывается общим `postgres_pool.open_postgres_pool_for_dsn` с теми же
  `connection_kwargs` (`autocommit`, `row_factory=dict_row`,
  `prepare_threshold`), что у приложения. Обязательный шаг runbook restore — в
  [deployment](./deployment.md#реестр-удалений-и-replay-после-restore).

## 2. История разговоров (S6/Q8)

`db/migrations/050_history/010_conversation_history.sql`:

| Таблица | Роль | Инварианты |
|---|---|---|
| `app.conversations` | Разговор: владелец, тред графа, заголовок, вид (`chat`/скрытый `research`/`subagent`), активность | `conversation_id` PK; `conversation_kind ∈ {chat, research, subagent}` (скрытые `research`/`subagent` не удаляются `purge_inactive_conversations`); индекс `(user_id, updated_at DESC)` |
| `app.messages` | Сообщения хода | `message_id` UNIQUE — идемпотентность; у пользователя может быть несколько ходов на run (очередь), у ассистента — один (`messages_run_assistant_uniq`); `seq` — identity; `caveat` — оговорка к ответу; `metadata` JSONB-объект (миграция `355_message_metadata`): `citations` без текста источников/PII; FK с `ON DELETE CASCADE` |
| `app.conversation_forks` | Ветка разговора: источник, точка ответа, тема/выдержка и снимок `user`/`assistant` до cut-off | `conversation_id` PK → `app.conversations` `ON DELETE CASCADE`; `context_messages` JSONB-массив с CHECK; частичный UNIQUE `(source_conversation_id, idempotency_key)`; `source_conversation_id` без FK — ветка переживает удаление источника |
| `app.run_messages` | Очередь сообщений внутри активного запуска | `state ∈ {queued, delivered, cancelled}`; `(run_id, idempotency_key)` UNIQUE; порядок по `seq`; `redacted_at` — когда текст заменён на `[redacted]`; FK на `app.runs`/`app.conversations` с каскадом |
| `app.steer_branch_proposals` | Pending-предложение отдельной ветки SmartSteerTriage | `status ∈ {pending, accepted, enqueued, dismissed, expired}`; `(run_id, idempotency_key)` UNIQUE; CHECK: pending несёт непустой `content` и `decided_at IS NULL`, решённый статус — пустой `content` и `decided_at`; FK на `app.users`/`app.conversations`/`app.runs` с каскадом и `resolved_*` с `SET NULL`; индексы владельца, запуска и pending |
| `app.fork_groups` | Durable группа ForkAdvisor (предложение или спекулятивный авто-запуск) | CHECK `kind`/`suggestion`/`status` и их согласованности; `source_run_id` UNIQUE; `source_excerpt <= 280`; `adjudication` JSONB-объект без текстов; FK на `app.users`/`app.conversations` с каскадом; `winner_branch_id` — ссылка на ветку без FK; индексы владельца/разговора и активных групп |
| `app.fork_group_branches` | Две read-only ветки спекулятивной группы | `branch_index ∈ {0, 1}`; UNIQUE `(group_id, branch_index)`, `conversation_id`, `run_id`; FK на группу/разговор с каскадом; `adopted_at` скрывает ветку до явного выбора владельца |
| `app.research_tasks` | Карточка фонового исследования 1:1 с durable-запуском | `run_id` UNIQUE → `app.runs` (`ON DELETE SET NULL`); `status ∈ {queued, running, completed, failed, cancelled, degraded}`; индекс `(user_id, created_at DESC, research_task_id DESC)` |
| `app.subagent_tasks` | Фоновая задача саб-агента: связь родителя со скрытым запуском и доставка результата | `status ∈ {active, succeeded, failed, cancelled, expired}`; `settled_generation <= generation` и `delivered_generation <= settled_generation`; терминал требует `finished_at` и `settled_generation = generation`; FK на `app.users`/`app.conversations` с каскадом; частичный UNIQUE эксклюзивного писателя; индексы карточек, активных и недоставленных |
| `app.subagent_task_inputs` | Инструкции поколений задачи (PII) | PK `(task_id, generation)`; UNIQUE `(source_run_id, source_tool_call_id)`; `run_id` UNIQUE; FK на `app.subagent_tasks` с каскадом |

`db/migrations/357_subagent_tasks/010_subagent_tasks.sql` создаёт обе таблицы и
расширяет `app.conversations.conversation_kind` значением `subagent`,
`app.runs.execution_class` значениями `subagent`/`subagent_followup` и CHECK
уведомлений видом `subagent_task_ready` и артефактом `subagent_task`.
Скрытый `subagent`-разговор и продолжение `subagent_followup` учитываются
константами видимости (`src/application/conversations/visibility.py`,
SQL-предикаты — `src/infrastructure/persistence/sql_visibility.py`):
служебный пользовательский вход `metadata.origin='subagent_followup'` скрыт
из пользовательских чтений, шаринга и кураторов; полный текст результата в
задаче не дублируется (`result_run_id` указывает на финальное сообщение
скрытого разговора).

`redacted_at` и частичный индекс по нему добавляет
`db/migrations/240_run_message_redaction/010_run_message_redaction.sql`, а
`db/migrations/330_conversation_forks/010_conversation_forks.sql` добавляет
`app.conversation_forks`; снимок создаётся в той же транзакции приёма первого
хода ветки, что запуск и сообщение пользователя. В `app.messages` контекст
ветки не копируется: там глобально уникальны `message_id` и пара
`(run_id, role)`.
`db/migrations/271_run_status_indexes/010_run_status_indexes.sql` добавляет
частичные индексы фоновых sweep'ов: `proposals_pending_created_idx`
(`app.proposals(created_at) WHERE status='pending'`),
`proposals_pending_run_idx` (`(run_id) WHERE status='pending'`) и
`runs_awaiting_updated_idx` (`app.runs(updated_at)
WHERE status='awaiting_decision'`).

`role ∈ {user, assistant}`; текст хранится только здесь. `app.run_events` —
транспорт доставки: его можно чистить раньше, а история живёт по правилу
неактивности. Так закрыт Q8: содержимое разговора в событиях ограничено окном
доставки; классы данных payload —
[security](./security.md#классы-данных-событий). Колонка
`app.messages.metadata` (`355_message_metadata`) — единый JSONB-объект
машинных метаданных сообщения (`citations`); CHECK требует объект,
пользовательский текст и PII туда не пишутся. `citations` сообщения —
проверенные `{kind, ref, status}`, снимок не раскрывает содержимое источников и
используется UI после reload.

`db/migrations/040_runs_lifecycle/020_run_event_retention_index.sql` — частичный индекс
`app.runs (finished_at) WHERE finished_at IS NOT NULL`.

### Контракт

- `ConversationRepositoryPort` (`application/conversations/ports.py`): `upsert`,
  `append`, `get`, `list_for_user` (исключает непринятые спекулятивные ветки
  через `fork_group_branches.adopted_at IS NULL`), `list_messages`, `get_fork`,
  `get_fork_by_idempotency`, `lock_fork_idempotency`, `create_fork`,
  `list_messages_up_to`. Запись проверяет владельца (чужой id →
  `ForbiddenError`); поиск по названию и `list_conversations` read-модели тоже
  скрывают непринятые ветки, а прямой `get`/история по id работают;
  идемпотентность fork сериализуется transaction-level advisory lock по паре
  `(source_conversation_id, key)`.
- `ConversationHistoryService`: идемпотентная запись «вопрос/финальный ответ»,
  заголовок из первой непустой строки (≤ 80 символов); финальный ответ
  принимает `metadata` (ключ `citations`), сохраняет его в
  `app.messages.metadata` той же вставкой. Worker передаёт metadata вместе с
  `FinalReply`, поэтому атомарная запись истории сохраняет citations;
  read-модель снимка читает `metadata` в сообщениях.
- `ListConversationsQuery` / `GetConversationPageQuery`: ACL и `NotFoundError`,
  лимит ≤ 200.

Кто пишет:

| Путь | Вопрос | Ответ |
|---|---|---|
| `AcceptTurnUseCase` (worker) | сразу при приёме, до claim | атомарно с терминалом в `RunFinalizerPort.finalize` |
| `SubmitTurnUseCase` (in-process) | после `accept` | до фиксации терминала, отдельной записью |
| `ResumeRunUseCase` | вопрос уже записан | до фиксации терминала, отдельной записью |

Порядок важен: вопрос — **до** `app.run_inputs` (иначе worker запишет ответ
раньше вопроса), ответ — до выдачи терминального конверта клиенту (после reload
ответ уже есть).

В worker-режиме на PostgreSQL ответ пишется той же транзакцией, что terminal и
событие (`supports_atomic_final_reply = True`): сбой истории откатывает финал,
делает один повтор и ставит `degraded(history_write_failed)` без `final_reply`.
Схема оформления — колонка `app.users.palette` (`NULL` — схема поставки).
Список допустимых имён живёт в `config/ui.toml`, поэтому CHECK в БД не заводится:
новая палитра не должна требовать миграции. Значение проверяет
`SetPaletteUseCase`, запись адресуется владельцу из проверенной сессии.

In-process путь и in-memory финализатор не атомарны: они пишут историю до
фиксации терминала, а `completed` при неудаче понижается до
`degraded(history_write_failed)`, чтобы ответ не выглядел восстановимым. Дубли
исключены по `message_id`. `app.messages` не связан FK с `app.runs`: retention
истории и журнала независимы.

Та же терминальная транзакция снимает `app.runs.steer_requested_at`: просьбу
«отправить сейчас» обслуживать уже некому, а отдельный `UPDATE` после финала
стоил бы лишнего round trip на каждый запуск. In-memory финализатор держит тот
же контракт, снимая флаг в своём терминальном переходе.

Остаток очереди закрывается там же: `app.run_messages.state = 'queued'` →
`'cancelled'`, а текст всех сообщений запуска в той же транзакции заменяется на
`[redacted]` с `redacted_at`. Строка остаётся в таблице — это фиксация «принято,
но не доставлено», а не удаление, поэтому после reload у завершённого запуска
нет вечного блока «ждут доставки», а PII после терминала не хранится. Reconcile,
который закрывает запуск мимо финализатора (`interrupted`,
`failed(input_missing)`), и `transition` в терминал (удаление разговора)
применяют то же правило в своей транзакции. SQL redaction вынесен в единый
`infrastructure/persistence/runs/message_redaction.py`
(`REDACT_TERMINAL_MESSAGES_SQL`, `REDACT_TERMINAL_MESSAGES_MANY_SQL`,
`REDACT_MESSAGES_SQL`, `CANCEL_QUEUED_MESSAGES_SQL`, `REDACTED_CONTENT`);
параметры — `(content, now, run_id|run_ids)`, поэтому финализатор, `transition`,
reconcile и `cancel_pending` используют одни и те же присваивания и guard.
In-memory очередь — отдельный адаптер, который
финализатор не видит, поэтому worker вызывает `cancel_pending` сам, если
терминальная реализация не объявила `cancels_pending_messages = True`; сбой
этого вызова остаётся предупреждением и не отменяет уже зафиксированный финал.

Постановка в очередь тоже не создаёт строку у завершённого запуска: после
поиска по `idempotency_key` адаптер читает `app.runs.status` под `FOR SHARE`.
Эта блокировка конфликтует с `FOR UPDATE` финала, поэтому сообщение, попавшее в
окно «сценарий прочитал `running`, финал уже закоммичен», отклоняется
`InvalidCommandError`, а не оседает `queued`. Повтор ключа до терминала
проверяется раньше статуса: сообщение, принятое до финала, возвращается
повторно без ошибки. После redaction повтор ключа отклоняется, а не возвращает
`[redacted]` как исходный ввод: исходного текста уже нет.

### Батчевые порты и cursor-контракт

Фоновые проходы и чтения снимков не делают N+1 round-trip:

- `RunRepositoryPort.get_many(run_ids)` — один `SELECT ... WHERE run_id = ANY`
  с дедупликацией id; отсутствующие пропускаются;
- `ProposalRepositoryPort.list_by_runs(run_ids)` — предложения по набору
  запусков одним запросом; `GetRunResumePlanQuery.execute_many` строит планы
  продолжения за один `get_many` + `list_by_runs` + `get_decisions`
  (история workspace не делает N+1);
- `BatchProposalRepositoryPort.expire_pending_many(proposal_ids, now)` — один
  `UPDATE ... WHERE proposal_id = ANY AND status = 'pending' RETURNING` (только
  фактически изменённые строки); `list_run_ids_with_pending(run_ids)` — один
  `SELECT DISTINCT run_id ... WHERE run_id = ANY AND status = 'pending'`;
  `ExpireStaleProposalsUseCase` использует их, если адаптер поддерживает
  протокол, иначе деградирует на поэлементные `expire`/`list_by_run` для узких
  двойников;
- `RunRepositoryPort.heartbeat_status` — один `UPDATE ... RETURNING` продлевает
  lease и возвращает `RunHeartbeatStatus(alive, user_deleted, cancel_requested,
  steer_requested)` (tombstone проверяется `EXISTS app.deleted_users` в том же
  запросе); worker тикает по нему вместо отдельных `heartbeat`/`is_cancel`/
  `is_steer`/`is_user_deleted`.

### Метрики запуска

`app.run_metrics` пишется терминальной транзакцией через общий upsert
`src/infrastructure/persistence/runs/run_metrics_sql.py` (`UPSERT_RUN_METRICS_SQL`
для финала и summary-вариант для reconcile), чтобы два адаптера не расходились
в колонках и порядке параметров. Миграция
`db/migrations/272_run_metrics_timing/010_run_metrics_timing.sql` добавляет
`claim_latency_ms`, `finalize_ms`, `checkpoint_ms`, `checkpoint_bytes`;
`checkpoint_bytes` считается по треду (`langgraph.checkpoints`/`checkpoint_blobs`/
`checkpoint_writes`) в терминальной транзакции, `checkpoint_ms` пока `NULL` до
подключения замера записи checkpoint.

Миграция `db/migrations/342_run_metrics_prompt_cache/010_run_metrics_prompt_cache.sql`
добавляет `cache_read_tokens`, `cache_creation_tokens` (BIGINT NOT NULL DEFAULT 0)
и `cache_hit_ratio` (DOUBLE PRECISION NOT NULL DEFAULT 0): первые две колонки
переносятся из usage-метаданных (`input_token_details.cache_read`/
`cache_creation` или сырых полей провайдера) через `UsageLedger` в
`run.terminal.usage`, `cache_hit_ratio` вычисляется как
`cache_read_tokens / max(1, input_tokens)`. Summary-вариант reconcile сохраняет
существующие cache-метрики строки при обновлении сводки.

Миграция `db/migrations/343_run_input_secret_refs/010_run_input_secret_refs.sql`
добавляет `app.run_inputs.secret_refs JSONB` (массив непрозрачных
`{secret_id, scope, binding_key}` с CHECK на массив) и удаляет legacy-колонку
`secrets`: сырые ключи больше не хранятся во входе запуска. Сериализация и
терпимый разбор — `src/infrastructure/persistence/runs/run_input_refs.py`,
чтение — `get_input_secret_refs`.

### Приём хода одной транзакцией

`PostgresTurnAcceptUnitOfWork` (`runs/turn_accept_postgres.py`) открывает одно
соединение и общую транзакцию; внутри неё `PostgresConversationRepository`
получает тот же `conn`, а транзакционно-связанный `TurnAcceptRunsPort` вызывает
`accept_with_input`, `get_run` и `lock_conversation_for_accept` с `conn`-параметром.
`accept_with_input` в этом случае открывает `conn.transaction()` как savepoint,
а без `conn` — собственную транзакцию и коммитит сам. `lock_conversation_for_accept`
берёт тот же advisory-lock `user_id` → `conversation_id` до конца внешней
транзакции, не занимая второе соединение пула; `get_run` читает строку запуска
на том же `conn`. Порядок приёма: advisory-lock
`user_id` → `conversation_id` → tombstone/цель → `INSERT app.runs` (+колонка
`required_credentials`) → `INSERT app.run_inputs`, затем upsert разговора и
`app.messages`. Исключение на любом шаге откатывает всю внешнюю транзакцию,
поэтому «запуск без хода» и «ход без запуска» не возникают. `PostgresRunRepository`
разбит фасадом на тематические mixin-модули `runs/run_repository_{accept,read,queue,reconcile}.py`
(публичный импорт через `run_store_postgres` сохранён); размер модулей и потолки
долга проверяет `scripts/quality/module_size.py --check`.

### 2a. Ссылки на разговор (read-only)

`db/migrations/050_history/030_conversation_shares.sql`:

| Колонка | Смысл |
|---|---|
| `share_id` | PK ссылки (не токен) |
| `conversation_id` | FK на разговор, `ON DELETE CASCADE` |
| `owner_user_id` | Владелец для ACL отзыва |
| `token_hash` | SHA-256 токена, UNIQUE; сырой токен не хранится |
| `snapshot_seq` | Последний `seq` сообщения на момент создания ссылки |
| `expires_at` | Конец 24-часового окна доступа |
| `revoked_at` | Время отзыва; `NULL` — ссылка активна до `expires_at` |

`ConversationShareStorePort` (`application/conversations/ports.py`): `create`,
`get_by_token_hash`, `list_for_conversation`, `extend`, `revoke_active`.
Состояние проверяет сценарий: истёкшая ссылка отличается от отозванной и
неизвестной. Отзыв не удаляет строку (аудит). Удаление разговора или
пользователя уносит ссылки каскадом.

Срез: `ConversationRepositoryPort.last_message_seq` и `list_messages_until`
возвращают сообщения до `snapshot_seq` включительно. Поэтому продолжение
разговора владельцем не меняет то, что видит получатель.

### 2b. Оценки ответов

`db/migrations/050_history/050_message_feedback.sql`:

| Колонка | Смысл |
|---|---|
| `conversation_id` | FK на разговор, `ON DELETE CASCADE` |
| `run_id` | Запуск, породивший финальный ответ |
| `user_id` | Автор оценки |
| `rating` | `1` или `-1`; снятие удаляет строку |
| `created_at`/`updated_at` | Время первой оценки и последнего изменения |

PK `(conversation_id, run_id)`: у запуска ровно один финальный ответ, повторный
клик меняет оценку. `MessageFeedbackStorePort` (`application/conversations/ports.py`):
`upsert`, `delete`, `list_for_conversation`. Индекс `(user_id, updated_at DESC)`
нужен для выборки предпочтений пользователя. Оценки удаляются каскадом вместе с
разговором.

### 2c. Файловая память: control plane без контента

Контент памяти, inbox и skills живёт в S3 (`MemoryContentPort`), а в PostgreSQL
хранится только тонкий control plane (`app.memory_workspace_state`,
`app.memory_workspace_revisions`, `app.memory_inbox`,
`app.memory_workspace_events`, `app.memory_curation_jobs`; миграции
`310_memory_workspace` и `320_memory_curator`): манифест ревизии содержит лишь
путь, размер и sha256, текстов файлов в БД нет.

- **Ревизия.** `allocate_revision_id` берёт id из identity-последовательности
  без удержания транзакции на S3 I/O; полный снимок пишется в immutable-префикс
  S3, затем `activate_revision` одной транзакцией под `SELECT ... FOR UPDATE`
  строки state проверяет `expected_epoch` и `expected_revision`, вставляет
  ревизию, обновляет `active_revision` и пишет событие. Несовпадение даёт
  `MemoryEpochChangedError`/`VersionConflictError`, а orphan S3-префикс
  удаляется best-effort; родитель ревизии — прежняя активная ревизия.
- **Куратор.** `finalize_curation` блокирует строки в порядке state → job (как
  Forget All), проверяет `status='running' AND attempts=...` (устаревшая
  попытка получает `job_lost`), `update_paused` (`paused`), `expected_epoch`
  (`discarded`), `expected_revision` (конфликт → `pending` или `failed` по
  `requeue_count`). При успехе одной транзакцией вставляется ревизия
  `author=curator`, обновляются active/watermark, помечаются `processed`
  только реально вошедшие inbox, пишется событие и терминальный статус job;
  `no_changes` фиксирует watermark/inbox/статус без ревизии. S3-подготовка
  идёт до транзакции, сбой транзакции откатывает её очисткой staging и
  финального префикса. Уведомление `memory.updated` публикуется после commit
  (детерминированный `notification_id`) и не откатывает ревизию.
- **Inbox.** `count_pending_for_user` считает pending-заметки владельца SQL-
  агрегатом по `(user_id, status)` без чтения текстов из S3; `create_inbox_item` в транзакции проверяет лимит pending-заметок и
  создаёт строку с `object_key`; текст лежит в S3, при ошибке/лимите объект
  удаляется best-effort. `discard_inbox_item` переводит заметку в `discarded`
  и удаляет объект; `mark_inbox_processed` обновляет только pending владельца.
- **Контролы и Forget All.** `set_controls` обновляет паузы и пишет событие
  `controls.updated`; `forget_all` одной транзакцией увеличивает
  `memory_epoch`, сбрасывает `active_revision`/watermark, удаляет ревизии и
  inbox, переводит активные задачи куратора в `discarded` (`forget_all`) и
  пишет `forget.completed`. Скиллы и `input/` не затрагиваются; S3-префиксы
  memory/inbox/staging чистятся best-effort, а `content_cleaned` честно
  сообщает о частичном сбое.
- **Retention.** История ревизий — окно сервиса: `list_cleanup_candidates`,
  `delete_revision` и удаление S3-префикса (последние 20 ревизий и не старше
  90 дней; активная ревизия не удаляется). Отдельной SQL purge-функции для
  файловой памяти нет; строки control plane удаляются с аккаунтом
  (`ON DELETE CASCADE`), контент — префиксом `users/<id>/` в S3.
- **Границы.** `require_memory_user` проверяет безопасный `user_id` (без
  разделителей/управляющих символов) до сборки S3-ключей; владелец проверяется
  в сервисе/репозитории. In-memory двойник
  `tests/support/storage/memory_workspace_store.py` повторяет порты для unit-
  тестов, но транзакционность PostgreSQL доказывают только integration-тесты.

### 2d. Secret Vault: `app.user_secrets`

Миграция `db/migrations/341_user_secrets_vault/010_user_secrets_vault.sql`
создаёт таблицу зашифрованных пользовательских секретов (области
`llm_provider`, `user_mcp`, `webhook`, `integration`). В ней только конверт
(`ciphertext`, `nonce`, `wrapped_dek`, `kek_version`) и метаданные
(`secret_id`, `user_id`, `scope`, `binding_key`, `display_hint`,
`allowed_hosts`, timestamps); открытого значения нет, `user_id` — `TEXT` с
FK на `app.users` (`ON DELETE CASCADE`). Частичный UNIQUE-индекс
`user_secrets_active_binding_uniq` на `(user_id, scope, binding_key) WHERE
revoked_at IS NULL` оставляет один активный секрет на привязку, а
`user_secrets_user_updated_idx` обслуживает список владельца.

- `PostgresUserSecretRepository` (`src/infrastructure/persistence/secrets/`)
  делает все запросы owner-scoped (`user_id` в каждом `WHERE`): `list_for_user`,
  `get`, `get_active_by_binding`, `upsert` (`ON CONFLICT ... WHERE revoked_at IS
  NULL DO UPDATE`), `revoke` (только активная строка владельца) и `touch`.
  Upsert не меняет `secret_id` победившей строки; сервис при гонке
  перешифровывает конверт под возвращённый id.
- `UserSecretsService` (`src/application/secrets/`) проверяет владельца,
  нормализует область/привязку/хосты, шифрует значение через `SecretCipherPort`
  и не логирует секрет. `resolve_secret` возвращает `SecretValue` только
  доверенной границе egress, отказывает для чужого/отозванного и обновляет
  `last_used_at` best-effort. Для запусков сервис отдаёт непрозрачные
  `RunSecretRef` (`refs_for_user`), а `resolve_ref` перед расшифровкой
  перепроверяет владельца, совпадение `scope`/`binding_key` и `allowed_hosts`
  (`src/domain/secret_egress.py`); привязки LLM/MCP — `provider.<id>` и
  `mcp.<id>` (`src/domain/secret_bindings.py`). `resolve_for_binding`,
  `get_active_metadata` и `revoke_by_binding` обслуживают discovery/настройки
  LLM и MCP без передачи сырых значений в UI.
- `app.run_inputs.secret_refs` хранит только ссылки на строки Vault (без
  значений); `app.run_inputs` удаляется терминальной транзакцией, а значения
  секретов остаются в зашифрованном `app.user_secrets` до отзыва/удаления.
- Конверт, KEK, AAD, egress и ротация описаны в
  [security](./security.md#secret-vault); таблица входит в
  `DELETION_PATHS` (явный `DELETE` раньше `app.users`), `db/catalog.toml`
  (владелец `secrets`, `sensitive`) и критические таблицы
  `scripts/db/restore_drill.py`.

### 2c-2. Куратор скиллов: control plane без контента

`PostgresSkillCuratorRepository` (`persistence/skill_curator/postgres.py`,
миграция `349_skill_curator`) хранит `app.skill_curator_state`,
`app.skill_curation_jobs`, `app.skill_proposals`; JSON предложений и
immutable-снимки `SKILL.md` живут в S3 (`users/<id>/skill_proposals/`,
`skills_history/`, `skills_staging/`). Все чтения/переходы предложений
owner-scoped; lease проверяет `attempts`. `finalize_skill_curation` одной
транзакцией блокирует state → job (`FOR UPDATE`), проверяет `attempts`,
`update_paused` (возвращает job в `pending`), вставляет предложения с
`ON CONFLICT (user_id, dedupe_key) DO NOTHING`, двигает watermark и фиксирует
статус; ошибка вставки откатывает всю транзакцию, после чего сервис удаляет
S3-объекты. Переходы `begin_apply/mark_applied/revert_apply/reject/rollback`
— CAS по статусу, `update_proposed_content` обновляет отпечаток/dedupe и
конвертирует unique-конфликт в `VersionConflictError`.

### 2c-3. SmartSteerTriage: pending-предложения ветки

`PostgresSteerProposalRepository` (`persistence/steer_triage/postgres.py`,
миграция `350_smart_steer_triage`) хранит `app.steer_branch_proposals`.
`create_pending` берёт advisory-lock по `run_id`, проверяет ключ
идемпотентности (тот же ключ + другой fingerprint — `IdempotencyConflictError`)
и лимит pending на запуск, затем вставляет строку; `list_pending_for_active_run`
делает join `app.runs` и отдаёт только pending активных статусов владельца;
`transition_pending` — CAS `pending → accepted/enqueued/dismissed/expired`,
очищающий `content` и ставящий `decided_at`. Все чтения и переходы
owner-scoped; чужое предложение неотличимо от отсутствующего.

### 2c-4. AdaptiveAutonomy, ForkAdvisor и расходы

Миграция `db/migrations/353_fork_groups/010_fork_groups.sql` создаёт `app.fork_groups`
(группа ForkAdvisor/арбитража с `source_run_id` UNIQUE, CHECK согласованности
kind/status/decided/finished/winner и JSONB `adjudication`) и
`app.fork_group_branches` (две ветки на группу, UNIQUE индекса/разговора/run,
`adopted_at`). Тем же файлом `app.runs.execution_class` принимает
`speculative_fork`. `PostgresForkGroupRepository` owner-scoped: идемпотентные
`create_group`/`add_branch`, CAS `claim_adjudication`/`complete_adjudication`/
`fail_group`/`resolve_proposal` и `adopt_branch`; транзакционный приём ветки
передаёт его через `TurnAcceptContext.fork_groups`.

`db/migrations/352_autonomy_mode/010_autonomy_mode.sql` создаёт
`app.user_autonomy_settings` (`user_id` PK → `app.users` `ON DELETE CASCADE`,
`mode ∈ {manual, high, unattended}` с дефолтом `manual`, `updated_at`) и
расширяет `app.decisions` колонками `actor_kind` (TEXT NOT NULL DEFAULT
`'user'`, CHECK `user|autonomy`), `autonomy_mode` и `autonomy_outcome`
(consistency CHECK: `user` → оба NULL; `autonomy` → режим `high|unattended` и
исход `silent_execute`). Старые решения наследуют `actor_kind='user'`.

- `PostgresUserAutonomySettingsRepository` (`persistence/autonomy/postgres.py`) —
  owner-scoped `get`/`set` (upsert по `user_id`); владелец читает и меняет
  только свою строку, остальные строки не возвращаются. Таблица входит в
  `DELETION_PATHS` как каскад от `app.users`, в `db/catalog.toml` (owner
  `autonomy`, tier T1, personal) и в критические таблицы restore drill.
- `PostgresUserSpendRepository` (`persistence/autonomy/spend_postgres.py`) —
  один owner-scoped `SELECT` по `app.run_metrics` с `JOIN app.runs` по
  `r.user_id = %s`: стоимость/число запусков/токены за сегодня (UTC) и 30
  дней, отдельные счётчики `priced_runs`/`unpriced_runs` (`cost_usd IS NULL`
  не приравнивается к нулю). Запрос только читает: enforcement spend-лимитов
  не реализован, `SpendLimitsConfig` остаётся декларацией.
- `app.decisions` получает `actor_kind`/`autonomy_mode`/`autonomy_outcome`
  через `PostgresProposalRepository` (`get_decision`/`get_decisions`/`decide`);
  отдельной таблицы событий автономии нет — аудит идёт существующим журналом и
  структурными логами без контента.

### 2e. `app.runs`: requested/resolved и CognitiveGearshift

`db/migrations/351_gearshift/010_gearshift.sql` добавляет к `app.runs`
`requested_model`/`requested_reasoning` (TEXT NOT NULL DEFAULT `''`, backfill из
`model`/`reasoning` для существующих строк с пустыми requested) и
`gearshift_gear` (TEXT NOT NULL DEFAULT `''`, CHECK
`runs_gearshift_gear_check`: `''|low|standard|high`). Resolved-поля
`provider`/`model`/`reasoning` остаются эффективным выбором запуска, а
`requested_*` хранят `'auto'` или явный выбор пользователя; `gearshift_gear`
фиксирует активную ступень на старте (`''` — машина передач не активна или
fallback). `RunRecord`/`RunRequest`/`ResumeRequest` и SQL accept/create
переносят эти поля без секретов и PII; `_to_record` для старых/частичных строк
даёт пустые значения по умолчанию. Отдельной таблицы событий передач нет.

## 3. Сборка без позднего связывания

`StorageBundle` (`src/bootstrap/factories/storage.py`) содержит все порты и
выбирает backend до создания контейнера. Production-фабрика
`build_postgres_storage(pool)` возвращает PostgreSQL-адаптеры; тестовая
`tests.support.container.build_inmemory_storage()` — двойники. `AppContainer`
и `RunStackDeps` типизированы портами, прокси и `_proxy_base` удалены.
`ensure_runtime_ready` не меняет хранилища: он выполняет MCP-discovery,
bootstrap-пользователя, reconcile/TTL и health-check.

In-memory-реализации доступны только тестам; production-контейнер без
PostgreSQL не создаётся. Для HITL `PostgresProposalDecisionUnitOfWork`
открывает одну транзакцию и передаёт connection-bound proposals/journal.

## 4. Миграции и ledger

`scripts/db/db_manager.sh` ведёт `app.schema_migrations (path, checksum, applied_at)`.
`init` и `migrate` применяют только файлы, которых нет в ledger; уже применённый
файл сверяется по SHA-256 без учёта CRLF/LF. Изменённый применённый файл
останавливает `db-setup` — нужна новая миграция, а не правка старой. Ledger также
падает, если применённый файл исчез с диска или новая миграция вставлена перед
уже применённой. `maintenance/*.sql` — repeatable-миграции с отдельным ledger
`app.maintenance_migrations (path, checksum, applied_at, applied_count)`:
`cron`/`db-release` пропускает неизменённый checksum, а новый или изменённый
применяет в одной транзакции с обновлением версии (`applied_count` растёт).
В `db/maintenance/` шесть файлов: `010_retention`, `020_cooling`,
`030_versions_checkpoints`, `040_drop_public_langgraph_copies`,
`050_notifications_retention`, `060_retention_lag`; функции обязаны быть
идемпотентными (`tests/integration/test_db_maintenance_idempotent.py`), ledger
проверяет `tests/integration/test_db_maintenance_ledger.py`. `make db-status`
показывает `maintenance_versions` — число записанных maintenance-файлов;
удалённый записанный maintenance-файл останавливает `cron`. Миграция
`273_redundant_indexes/010_drop_redundant_indexes.sql` удаляет дублирующий
индекс `memories_current_idx` (безопасный no-op после `340_memory_v1_drop`).
Миграция `274_langgraph_indexes/010_checkpoint_thread_indexes.sql` идемпотентно
создаёт индексы LangGraph 3.3.0 по `thread_id`
(`checkpoints_thread_id_idx`, `checkpoint_blobs_thread_id_idx`,
`checkpoint_writes_thread_id_idx`): bootstrap помечает версии 0..9 и
`AsyncPostgresSaver.setup()` их пропускает; legacy `public.*` копии удаляют
`183`/`040`.

## 4a. Решение: raw SQL и ledger, без ORM и Python-ревизий

Runtime остаётся на `psycopg` и явном SQL, схема — SQL-файлы и ledger. Переезд на
ORM или Alembic не окупается:

- автогенерация Alembic требует SQLAlchemy `MetaData` — второго описания тех же
  таблиц рядом с доменными dataclass;
- `ON CONFLICT`, `RETURNING`, `FOR UPDATE`, advisory locks и connection-bound
  UoW всё равно остаются ручным SQL (SQLAlchemy их поддерживает, но выгода — в
  переписывании, а не в возможности);
- Alembic хранит revision, а не checksum: правку применённого файла он не ловит;
- `maintenance/*.sql` намеренно переприменяются, и версия для них — отдельная
  система, а не revision graph;
- downgrade, за которым обычно идут в Alembic, в проекте не требуется.

Пересмотреть решение, когда появится хотя бы один триггер: несколько сред или
веток деплоя и нужен единый `current/upgrade`-контракт; требование downgrade или
expand-contract; параллельные PR стабильно конфликтуют по числовым префиксам;
нужен in-process bootstrap тестовой БД без `psql`/Docker; нужна автоматическая
проверка drift между БД и файлами; новый bounded context с действительно
динамическими запросами, где Core даёт измеримый выигрыш.

Если переезд случится, порядок такой: сначала Alembic-only с raw SQL для `app.*`,
baseline совпадает с текущим ledger, checksum-проверка остаётся своей,
`langgraph`/`public` и `maintenance` — вне Alembic. SQLAlchemy Core — отдельным
пилотом на одном контексте, без big-bang.

Ledger — миграционный журнал, а не schema-management: он не находит drift после
ручного изменения схемы, не умеет downgrade и baseline существующей БД (первый
запуск переприменяет все файлы). Защиту от двух одновременных release даёт
advisory lock `scripts/db/db_release.py`, а не сам ledger. Версионирование
maintenance закрыто отдельным repeatable-ledger `app.maintenance_migrations`
(path, checksum, applied_at, applied_count): неизменённые файлы пропускаются,
изменённые переприменяются; ledger записывается той же транзакцией, что и
изменение функций, и остаётся read-only для runtime-роли.

## 5. Production-политика

- `config/persistence.prod.toml`: `auto_setup=false`.
- В production недоступная БД — ошибка старта/readiness, а не `InMemorySaver`.
  In-memory fallback удалён из `PersistenceConfig` и bootstrap; явный
  `create_in_memory_persistence()` остаётся тестовым helper'ом. Схема LangGraph
  зафиксирована (`langgraph`), отдельного ключа настройки схемы нет.
- UI не выполняет reconcile/expiry/курацию памяти: `ensure_runtime_ready(...,
  run_startup_maintenance=False)`. Это делает worker.
- Схему меняет `make db-release` (`scripts/db/db_release.py`): держит session-level
  advisory lock `(72401, 30)`, применяет SQL-ledger и вызывает
  `AsyncPostgresSaver/Store.setup()`. Runtime-роль не должна иметь DDL-прав.
- `/readyz` проверяет пул (`SELECT 1`), ledger, обязательные таблицы и
  совпадение версии схемы со сборкой. Список таблиц — `REQUIRED_SCHEMA_TABLES`
  в `checkpointer.py`: `app.runs`, `app.schema_migrations`,
  `app.conversations`, `app.memory_workspace_state`, `langgraph.checkpoints`,
  `langgraph.store`.
- Backup: `make db-backup` (`pg_dump` custom format + checksum), restore —
  `make db-restore FILE=...` с отдельным `RESTORE_DATABASE_URL` и явным
  подтверждением. Restore сверяет `.sha256` перед `pg_restore`; в compose-режиме
  без `RESTORE_DATABASE_URL` восстанавливает в живую БД стенда, поэтому для
  drill используйте direct-режим с отдельной базой. Артефакты — в `backups/`
  (gitignored).
- Connection budget считается на инсталляцию: `pool.max_size` одного процесса
  не является лимитом UI + worker + release + maintenance. Перед beta лимит
  managed PostgreSQL проверяется отдельно.
- Общий пул создаёт и закрывает инфраструктурный владелец lifecycle
  `src/infrastructure/persistence/postgres_pool.py::open_postgres_pool`;
  LangGraph-checkpointer (`src/agent_core/persistence/checkpointer.py`) получает
  уже открытый пул через узкую зависимость `postgres_pool` и не управляет его
  созданием/закрытием. Storage по-прежнему выбирается до сборки потребителей
  (§3): backend должен выбираться до сборки runtime.
- `/readyz` сравнивает последний путь ledger с последним файлом
  `db/migrations/*/*.sql` сборки (`src/agent_core/persistence/schema_version.py`).
  Расхождение — 503 и ERROR-лог с `expected`/`applied`: процесс с кодом и схемой
  разной версии не получает трафик. Порядок выкладки и апгрейд-путь N-1 —
  `docs/arch/deployment.md`.
- Restore drill автоматизирован: `scripts/db/restore_drill.py` (seed A/B → backup →
  restore в отдельную БД → release → replay → проверки ledger/sentinel) и
  `make db-restore-drill`; upgrade-path — `db_upgrade_smoke.py --prepare` + CI job
  `restore-drill`. RPO/RTO задаются требованиями стенда и в коде не хранятся.

## 6. Retention

Источник сроков и путей удаления — `db/catalog.toml`. Расхождение каталога и
этой таблицы валит `uv run python scripts/db/db_catalog.py --check`; contract-тест
`tests/contract/test_db_catalog.py` проверяет полноту каталога.

| Срок | Таблицы | Механизм |
|---|---|---|
| окно сервиса (20 ревизий / 90 дней) | S3 `users/<id>/memory/rev_<N>/` | `MemoryWorkspaceService.cleanup_history` удаляет ревизии вне окна (кроме активной) и их S3-префиксы best-effort; Forget All и удаление аккаунта чистят соответствующие префиксы; отдельной SQL purge-функции нет |
| 3 дня (заявленный) | исходные файлы пользователя в S3 (`users/<id>/input/`) | `StorageConfig.ttl_days=3`; бакетный lifecycle не используется (общий бакет с бессрочной памятью); автоматический application sweeper пока не реализован (открытый долг в `docs/plans/plan.md`); приложение удаляет объект при удалении аккаунта/явном удалении |
| до удаления аккаунта | `app.users`, `app.memory_workspace_state`, `app.memory_workspace_revisions`, `app.memory_inbox`, `app.memory_workspace_events`, `app.memory_curation_jobs`, `app.skill_curator_state`, `app.skill_curation_jobs`, `app.skill_proposals`, `app.steer_branch_proposals`, `app.fork_groups`, `app.fork_group_branches`, `app.mcp_servers`, `app.mcp_server_tools`, `app.user_llm_providers`, `app.user_secrets`, `app.user_autonomy_settings`, `app.goals`, `app.goal_runs`, `app.research_tasks`, `app.subagent_tasks`, `app.subagent_task_inputs`, `app.user_triggers`, `langgraph.store` | удаление аккаунта (PG-строки и весь S3-префикс `users/<id>/`, включая память, skills, inbox, input, staging, и legacy `documents/<id>/`); Store — идемпотентный sweep по префиксу |
| до удаления разговора | `app.conversation_shares`, `app.conversation_forks`, `app.message_feedback`, `app.web_search_usage` | FK-каскад от `app.conversations` |
| до терминала запуска | `app.run_inputs` | worker удаляет вход после финала; каскад от `app.runs` |
| сутки после терминала запуска | `app.run_messages` | текст обнуляется при терминале, `purge_run_messages(interval '1 day', 5000)` удаляет строку; каскад от `app.runs` |
| 7 дней после удаления | `app.conversations` | `purge_soft_deleted_conversations(interval '7 days', 500)` — разговор с `deleted_at` старше окна удаляется физически вместе с сообщениями и тредом LangGraph; до этого он скрыт из списка, но восстановим |
| 6 месяцев | `app.conversations`, `app.messages`, `langgraph.checkpoints`, `langgraph.checkpoint_blobs`, `langgraph.checkpoint_writes` | `purge_inactive_conversations(interval '6 months', 500)` — только разговоры `conversation_kind='chat'` без активности, кроме `accepted`/`running`/`awaiting_decision`; скрытые `research`/`subagent` живут до удаления аккаунта; сообщения и тред LangGraph уходят вместе с разговором; `purge_old_checkpoints(interval '6 months', 2000)` — целым тредом и без активного запуска |
| 180 дней | `app.proposals`, `app.decisions`, `app.operations`, `app.runs`, `app.run_metrics`, `app.trigger_runs` | `purge_terminal_runs(interval '180 days', 500)` (каскад уносит proposals/decisions/operations/metrics; тем же проходом удаляются старые `trigger_runs`) |
| 30 дней | `app.run_events`, `app.deleted_conversations`, `app.notifications` | `purge_terminal_run_events(interval '30 days', 5000)`; `purge_deleted_conversations(interval '30 days', 5000)` — tombstone после окна «забытой вкладки»; `purge_expired_notifications(interval '30 days', 5000)` — транспорт уведомлений |
| 90 дней | `app.mcp_call_events` | `purge_mcp_call_events` |
| сутки после истечения | `app.sessions`, `app.password_reset_tokens` | `purge_expired_sessions(interval '1 day', 5000)` и `purge_expired_password_reset_tokens(interval '1 day', 5000)`, обычный индекс по `expires_at` |
| до удаления аккаунта + 30 дней после отзыва | `app.api_tokens` | `purge_revoked_api_tokens(interval '30 days', 5000)` по `COALESCE(revoked_at, expires_at)` (индекс `api_tokens_purge_idx`): активный бессрочный токен даёт `NULL` и не удаляется, отзыв после истечения хранение не укорачивает |
| переживает удаление аккаунта | `app.deleted_users`, `app.deleted_user_threads` | durable tombstone и карта тредов для fencing и повторной очистки |
| постоянно | `langgraph.checkpoint_migrations`, `langgraph.store_migrations` | версии схемы LangGraph, обновляются апгрейдом библиотеки |

`pg_notify`-эмиттеры (`src/infrastructure/persistence/pg_notify.py`)
встроены в существующие транзакции: append журнала (`run.events`), финализатор
(`run.terminal`/`run.status`), приём/claim/requeue/transition запусков и
`notification.created` только при реальном INSERT уведомления. Канал —
HMAC-SHA256 от `user_id` и секрета `LISTEN_NOTIFY_SECRET`/`APPLICATION_KEY`
(≤63 байт, без открытого идентификатора), сигнал — JSON ≤256 байт без PII;
откат транзакции сигнал не доставляет. Class default эмиссии —
`LISTEN_NOTIFY_ENABLED=false`; в поставке включено в
`environment/.env.local.sample` и `.env.prod` после локального W7-замера
(условия и polling fallback — [src_ui_reflex](./src_ui_reflex.md), команды —
[plan](../plans/plan.md)); UI-слушатель —
`src/ui_reflex/runtime/pg_notify_listener.py`, его wake-политика описана
в [src_ui_reflex](./src_ui_reflex.md).

При занятом advisory-lock функции `maintenance/010_retention.sql`,
`030_versions_checkpoints.sql` и `050_notifications_retention.sql` возвращают
`NULL` — проход не выполнялся; это отличимо от `0` удалённых строк.
`purge_revoked_api_tokens` берёт ключ `(72401, 20)`; имя задания —
`cleanup-api-tokens-30d` (08:40 UTC), ручной прогон `db-cleanup` вызывает ту же
функцию.

`langgraph.store` строки по префиксу `<user_id>.` — legacy от прежних
версий приложения; их идемпотентно удаляет sweep аккаунта.

`purge_orphan_checkpoint_rows(...)` удаляет `checkpoint_writes`/`blobs` без
родительского `checkpoints`; отдельный sweep не зависит от удаления старых
тредов и работает в обеих схемах. `p_limit` — размер батча для каждой таблицы
в каждой схеме, а не общий потолок за вызов.

`db/maintenance/020_cooling.sql` включает `lz4`-сжатие горячих JSONB/TEXT/BYTEA
колонок и индексы под предикаты retention. Партиционирование `app.run_events`
не включено: глобальный `UNIQUE(event_id)` несовместим с разбиением по времени.

Функции идемпотентны; без `pg_cron` доступны для ручного запуска.

Функции возвращают число удалённых строк (при занятом advisory-lock — `NULL`).
`scripts/db/db_manager.sh cleanup` печатает по каждому проходу
`result=<N|lock_busy> duration_ms=<ms>`: `NULL` отображается как `lock_busy`, а
длительность измеряется по `clock_timestamp()`, поэтому занятый lock отличим от
«чистить нечего».

`maintenance.retention_lag()` (`060_retention_lag.sql`) — read-only `STABLE`
функция без advisory-lock: возвращает `zone`, `eligible_count`,
`oldest_eligible_at`, `lag_seconds` по 11 возрастным retention-зонам
`010/030/050`, `checkpoints_threads` (единица — тред, а не строка) и
`checkpoint_orphan_rows` (без возраста). Условия и интервалы совпадают с
`purge_*`; команда `sh scripts/db/db_manager.sh retention-lag` печатает backlog
(`ORDER BY zone`) и не меняет данные. Функция доступна после применения
maintenance через `make db-release`/`db-cron`. Parity
`eligible_count`/`oldest` с фактическим числом удаляемых строк на seeded данных
проверяет `tests/integration/test_retention_parity.py` (составные зоны
checkpoint-тредов исключены явно); unit-тест сверяет интервалы с дефолтами и
запрещает дублировать аргументы в cron/cleanup.

Read-only локальный замер latency планов readiness/checkpoint/store/retention —
`scripts/ops/schema_perf.py` (`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`, DSN
только `SCHEMA_PERF_DATABASE_URL`/`--dsn`, `synthetic: true`, p50/p95 по
`--repeats`, порог `--max-p95-ms` → exit 1). Запись в БД исключена:
соединение read-only, только SELECT/EXPLAIN.

## 7. UI

`src/ui_reflex`: `ChatState.conversations` (`ListConversationsQuery`),
`open_conversation` (`GetConversationPageQuery` + `thread_id` разговора),
`new_chat` создаёт новые `conversation_id`/`thread_id`.

## Тесты

- `tests/unit/application/test_history.py` — дедупликация, заголовок, ACL,
  запись из `SubmitTurnUseCase`/`AcceptTurnUseCase`/`RunWorker`;
- `tests/integration/test_postgres_conversation_store.py` — реальные таблицы,
  порядок `seq`, дедупликация;
- `tests/integration/test_port_parity.py` и
  `tests/integration/test_postgres_ports_parity.py` — parity-контур портов:
  базовые (`RunRepository`, `ConversationRepository`, `UserMCPRepository`) и
  расширенные (`goals`, `notifications`, `feedback`, `shares`, HITL
  proposals/UoW, user LLM providers). Один сценарий исполняется на
  InMemory-двойнике и на PostgreSQL с одинаковыми ожиданиями. Проверяется
  семантика, а не CRUD: порядок и владелец в выборках, идемпотентность,
  дедупликация журнала и истории, optimistic locking/epoch, границы
  soft-delete. Файловая память проверяется отдельными integration-тестами
  (`test_postgres_memory_workspace.py`, `test_postgres_memory_curation.py`).
  Это единственные integration-модули, которым разрешён импорт `tests.support`:
  предмет проверки — равенство реализаций, поэтому contract-тест архитектуры
  делает узкое исключение ровно для parity-модулей;
- `tests/integration/test_postgres_shares.py` — хеш токена, заморозка среза,
  TTL/продление, отзыв, коллизия токена и каскадное удаление ссылок;
- `tests/integration/test_postgres_feedback.py` — upsert оценки, снятие и каскад;
- `tests/unit/infrastructure/test_run_heartbeat_status_sql.py`,
  `test_run_status_indexes_batch_sql.py`, `test_message_redaction_sql.py` — SQL
  контракт heartbeat, батчевых портов, redaction и миграции 271;
- `tests/unit/application/test_heartbeat_status_poll.py`,
  `test_expire_stale_batching.py` — поведение worker-тика и TTL-прохода через
  батчевые порты;
- E2E worker'а собирается с `run_startup_maintenance=False`: глобальный
  reconcile/TTL не меняет чужие запуски в dev-БД.
