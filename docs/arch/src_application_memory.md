# src/application/memory + app.memories — Memory v1

> Реализовано 2026-10-31; слой LLM-извлечения вынесен в infrastructure (сверка
> 2026-12-15). Слои: `src/domain/memory.py` (модель и `DEFAULT_SLOT_REGISTRY`),
> `src/application/memory/{dto,ports,jobs_ports,service,extraction,jobs}.py`
> (`extraction.py`: `MemoryExtractorPort`, `ExtractedMemory`,
> `DeterministicMemoryExtractor`),
> `src/infrastructure/llm/memory_extraction.py` (`LLMMemoryExtractor` и
> Pydantic-схемы ответа), `src/infrastructure/persistence/memory/{postgres,jobs_postgres}.py`,
> UI — секция «Память» в `src/ui_reflex`.

## Принцип

**Агент предлагает, что запомнить; приложение решает, что принято, где
действует, сколько хранится и на что влияет.**

- Память не меняет пользовательские данные и не расширяет полномочия.
- Semantic-кандидат создаётся только из пользовательского ввода; `active`
  появляется только через `confirm`/`revise`.
- Episodic активен сразу после валидации, но не попадает в pinned.
- Pinned — детерминированная проекция confirmed active pinnable-слотов.

## Модель

`app.memories`: `memory_id`, `logical_id`, `revision`, `kind`
(`semantic|episodic|procedural`), `slot_key`, `value`, `content`, `scope_type/id`,
`origin_type`, `assertion_mode`, `confirmation_state`, `status`,
`source_refs`, `supersedes_id`, `is_pinned`, периоды, `expires_at`, `run_id`,
`source_segment_id`, `memory_epoch`, `policy_version`, `deleted_at`.

Инварианты (БД + домен):
- pinned ⇒ semantic + active + confirmed;
- один active на `(user_id, slot_key, scope_type, scope_id)` (set-слоты хранят
  массив в `value`);
- `semantic` обязан иметь `slot_key`; candidate/episodic active — `expires_at`;
- `supersedes_id` — запись того же пользователя;
- идемпотентность: `(user_id, source_segment_id, extractor_version, slot_key)`;
- `memory_epoch` растёт при Forget All; старые jobs отбрасываются.

Сопутствующие таблицы: `app.memory_user_state` (`memory_revision`,
`memory_epoch`, `read_paused`, `write_paused`), `app.memory_events` (аудит без
content).

## SlotRegistry

Стартовые слоты объявлены один раз в `DEFAULT_SLOT_REGISTRY`
(`src/domain/memory.py`): `communication.language`,
`communication.detail_level`, `task.constraints`, `task.output_format`.
`update_mode`: `replace` (скаляр), `set_add_remove` (множество), `append`.

Extractor/сервис не может придумать новый слот: неизвестный ключ — ошибка.
`LLMMemoryExtractor` берёт из того же реестра `_slots` и систему-подсказку
(`_slot_prompt_lines`), а неизвестный `slot_key` из ответа модели отбрасывает;
второй копии списка слотов в infrastructure нет.

## Use cases

`MemoryService`: `propose`, `confirm`, `revise`, `reject`, `set_pinned`,
`delete`, `forget_all`, `list_memories`, `search`, `build_context`,
`record_episodic`, `set_controls`, `record_system_event`.

- `propose`: candidate, expiry 30 дней, scope/slot из серверной проверки.
- `confirm`: atomic activate + supersede того же слота; `expected_revision` →
  `version_conflict` вместо молчаливой перезаписи.
- `revise`: новая ревизия, старая — `superseded`; source segment не копируется.
  Semantic правится через слот, episodic — как текст (с сохранением `expires_at`),
  procedural — как текст правила. UI передаёт сырой текст (`raw_value`), а тип
  значения (список/скаляр) определяет схема слота, не клиент.
- `delete`: мягкое удаление, `content='[deleted]'`, `value=NULL`,
  `is_pinned=false`, `deleted_at=now`; projections пересобираются при следующем
  model call.
- `forget_all`: все записи revoked + epoch++; suppression-маркеры всех
  сегментов пишутся одним пакетным вызовом `suppress_many` (пары
  `(source_segment_id, slot_key)` дедуплицируются).
- `list_memories`: выборка ограничена (по умолчанию 200, максимум 500) и
  обрезается в хранилище; UI не читает всю память пользователя.
- `build_context`: pinned JSON (schema_version, memory_revision, confirmed,
  unresolved_conflicts, degradation_status), лимиты 1200 токенов / 4000 chars /
  16 items; порядок вытеснения: task constraints → plan →
  communication → прочее; task-scope перекрывает global для того же слота.
  Выборка ограничена в хранилище: `list_context_records` возвращает только
  confirmed active semantic (pinned) и procedural в применимом scope, с лимитом
  `max(16, max_context_items * 4)`, поэтому прикладной слой не читает всю
  историю памяти. Аудит `memory.projection.built` пишется один раз на пару
  `(memory_epoch, memory_revision)`: локальный кэш сервиса (до 1024 записей) и
  проверка `record_projection_event` (`INSERT ... WHERE NOT EXISTS`) в
  хранилище; сбой аудита даёт `WARNING` и не ломает чтение контекста.
- `search`: current/historical, semantic current только confirmed, удалённое не
  возвращается; SQL — exact slot + FTS/ILIKE. Backend/read disabled —
  `degradation_status`, а не «ничего не найдено».

## Procedural memory

Правила процесса (`kind=procedural`) создаются как кандидаты через UI
(«Новое правило работы») или инструмент `propose_procedure`. Активными они
становятся только через `confirm`; `is_pinned` к ним не применяется. В
`MemoryService.build_context` подтверждённые active-правила попадают отдельным списком
`procedures` (id, revision, content, scope, run_id) и не дают прав на действия.
Редактирование — `revise` (новая ревизия), удаление — общий `delete`.

## Пользовательские переключатели

`memory_user_state.read_paused` убирает память из `build_context` и `search`
(`degradation_status='read_paused'`) и поднимает `memory_revision`. Пауза
вступает в силу на следующем ходе и на HITL-resume: resumed-ход пересобирает
контекст через `memory_context_provider`, и пустой контекст даёт явное
аннулирование ранее вложенного блока `memory_context` системным сообщением.
История чекпоинта не переписывается — старый блок остаётся в сообщениях, но
перестаёт быть действующим указанием; непустой контекст заменяется актуальной
копией. Сбой провайдера на resume не отменяет продолжение: ход идёт без
обновления, причина остаётся в логе.

`write_paused` блокирует `propose`, `propose_procedure`, `confirm`, `revise` и
`record_episodic`; удаление, отказ, unpin и Forget All остаются доступны.
Пауза записи останавливает и обработку: pending memory job не читает сегмент и
не вызывает extractor, а возвращается в `pending` с `lease_until = now + 5m`
(`MEMORY_JOB_PAUSED_RETRY`) и обрабатывается после снятия паузы — не
`completed` и не `failed`. Claimable-выборка task-loop (`list_claimable`)
исключает пользователей с `write_paused` в SQL (`NOT EXISTS` по
`app.memory_user_state`), не читая состояние каждого job отдельно; in-memory
адаптер связывается с репозиторием памяти (`bind_memory`) и повторяет этот
фильтр. Новые jobs в паузе не ставятся: финал run и reconciliation пропускают
таких пользователей, поэтому runs, завершённые в паузе, доставляются
reconciliation после её снятия (окно 7 дней). Оба переключателя — per-user,
меняются из раздела «Память».

## События памяти

`app.memory_events` пишет `memory.candidate.created`, `memory.confirmed`,
`memory.rejected`, `memory.superseded`, `memory.deleted`,
`memory.forget.completed`, `memory.search.completed`,
`memory.projection.built`, `memory.job.discarded_stale_epoch`. Content в
metadata не попадает: только id/слот/kind/счётчики.

## Durable jobs

После `completed` run-worker ставит `app.memory_jobs` (`user_id`, `run_id`,
`memory_epoch`, `run_created_at`); pending jobs обрабатывает отдельный
`src.bootstrap.entrypoints.memory_worker` со своим advisory lock. Processor читает
**все** пользовательские ходы запуска из `app.messages` по `run_id` (у запуска
бывает несколько ходов из очереди), склеивает их в порядке `created_at`,
`message_id` и применяет extractor (детерминированный baseline
`DeterministicMemoryExtractor` или `LLMMemoryExtractor` при
`llm_extractor_enabled`), проверяет suppression и эпоху. Порт, `ExtractedMemory`
и baseline живут в `src/application/memory/extraction.py`; LLM-адаптер,
Pydantic-модели ответа и prompt — в `src/infrastructure/llm/memory_extraction.py`.
При ошибке/пустом ответе модели адаптер возвращает результат
`DeterministicMemoryExtractor`. Вызов extractor'а обёрнут в `trace_context`: спаны
LLM-извлечения несут `user.id` и `run_id`/`job_id` в metadata (тег
`memory_extractor`), поэтому их можно сопоставить с запуском. Фабрику контекста
передаёт composition root: прикладной слой не импортирует `agent_core`, а без
фабрики трейсинг выключен. Пауза записи проверяется до чтения сегмента: job
откладывается (`mark_deferred`, тот же `pending` с будущим `lease_until`), текст
не уходит во внешнюю модель, а `attempts` не расходуется. Job отбрасывается
(`discarded`), если его эпоха старее текущей **или** run создан раньше
последнего Forget All (`epoch_updated_at`).
Ожидаемая эпоха передаётся в `propose`/`record_episodic` и сверяется в той же
транзакции, которая пишет запись: Forget All, случившийся во время extraction,
выигрывает и не даёт воскресить удалённые данные.
Повторная постановка того же сегмента не создаёт дубль: job уникален по
`(user_id, source_segment_id)`. Записи памяти дедуплицируются отдельно — по
`(user_id, source_segment_id, extractor_version, slot_key)`. При старте pending
jobs дочитываются; reconciliation в memory-worker ставит job для завершённых
runs, у которых запись потерялась между финалом и enqueue, а тот же цикл
периодически применяет `expire_stale` (TTL кандидатов и эпизодов). Обработка
памяти идёт отдельным процессом и не блокирует очередь запусков.

`running` job удерживает `lease_until`; второй процесс не забирает живой job, а
после истечения lease просроченный running снова становится доступным.
Терминальные записи проверяют `updated_at`/`lease_until`: процесс, чей lease
истёк, не перезапишет результат нового claim. `failed` job для того же сегмента
переоткрывается при новом enqueue, поэтому три неудачные попытки не теряют
извлечение памяти навсегда.

`app.memory_suppressions` хранит `(user_id, source_segment_id, slot_key)` после
delete/forget; старый job не может восстановить удалённое. Forget All пишет
маркеры пачкой через `suppress_many` (одним SQL `INSERT ... SELECT FROM unnest`
с `ON CONFLICT DO UPDATE`), одиночный `suppress` остаётся для delete/revise.
Маркеры чистятся cron-функцией `maintenance.purge_expired_memories`, она же
удаляет старые superseded/deleted записи и завершённые jobs.

## Связь с удалением данных

Удаление разговора и аккаунта намеренно не трогает `app.memories` каскадом
само по себе: память — самостоятельная сущность со своими контролами
(«Очистить всю память» = Forget All, пауза чтения/записи), а не производная
разговора. Поэтому pending job, поставленная до удаления, остаётся в очереди:
processor дочитывает пользовательские ходы из `app.messages` по `run_id` и
пишет память из этого текста. Это осознанное решение, а не пропущенная
очистка: обещание пользователю в «Настройках» прямо говорит, что память
очищается отдельно. Полная очистка при удалении аккаунта — каскад
`AccountDataPort`.

## Доставка агенту

`RegistryRunExecutor` получает `memory_context_provider`; перед каждым ходом
строит `MemoryContext` и добавляет `<memory_context trust_level="untrusted_data">`
после статического system prompt, перед `user_request`. Сбой памяти не отменяет
ход. `search_memory` — read-only инструмент, identity из `configurable.user_id`.

## UI

Маршрут `/memory`, секция «Память»: карточки со статусом, kind, scope,
источником (все `source_refs`, включая run), датой; подтверждение/отклонение
кандидатов, pin/unpin, удаление, исправление значения/текста эпизода, история,
«Очистить всю память», переключатели «не использовать» и «не записывать». Все действия идут через
application use cases; в state — только JSON-примитивы. `rx.cond` с явными
bool-флагами (`has_memories`, `has_memory_candidates`).

## Флаги

`MemoryConfig` (`MEMORY_*`), все по умолчанию **false**:
`read_enabled`, `write_enabled`, `pinned_enabled`, `episodic_enabled`,
`semantic_candidates_enabled`, `procedural_enabled`, `llm_extractor_enabled`.

Выключение read не удаляет данные; выключение write не останавливает удаление
и TTL cleanup. Флаги применяются на границе сессии.

## Retention

Episodic — 90 дней, candidate — 30 дней, confirmed preference — до отзыва,
superseded — ограниченный аудит-срок. Cleanup — cron-функция
`maintenance.purge_expired_memories`; `expires_at` проставляется при записи.

## Границы v1

- Нет векторной БД/graph и hybrid search — следующий срез.
- Durable jobs реализованы; extractor: детерминированный baseline в
  `application/memory/extraction.py` и `LLMMemoryExtractor` в
  `infrastructure/llm/memory_extraction.py` (structured output по
  `DEFAULT_SLOT_REGISTRY`, fallback при сбое).
- Procedural memory реализована как подтверждаемые правила; самомодификация
  системного промпта агентом не реализуется.
- `search_memory` не принимает identity/scope от модели.
- Manifest model call содержит `memory_revision`, id/revision использованных
  записей, excluded, policy_version и degradation_status.

## Тесты

- `tests/unit/test_memory.py` — state machine, confirm/conflict, set-слоты,
  scope, pinned limits, delete/forget, replay, ACL, disabled flags, episodic.
- `tests/integration/test_postgres_memory.py` — реальный PostgreSQL:
  propose → confirm → revise → search → delete.
- `tests/unit/test_memory_procedural.py` — правила: candidate→active, контекст, revise/delete, запрет pin, инструмент.
- `tests/unit/test_memory_controls.py` — read/write pause, правка эпизода, все `source_refs`.
- `tests/unit/test_run_executor.py` — resume пересобирает memory-контекст и
  аннулирует старый блок при `read_paused`.
- `tests/unit/test_memory_jobs.py` — jobs, stale epoch, suppression, LLM-extractor fallback,
  атрибуты трейсинга экстракции (`user.id`, `run_id`/`job_id`).
- `tests/unit/test_memory_slot_sources.py` — слоты и prompt `LLMMemoryExtractor`
  совпадают с `DEFAULT_SLOT_REGISTRY`, без ручных копий.
- `tests/unit/bootstrap/test_memory_extractor_wiring.py` — выбор baseline или
  LLM-адаптера в composition root по флагу.
- `tests/unit/test_memory_eval_runtime.py` — runtime-прогон memory-кейсов фикстуры.
- `tests/unit/test_harness_eval_cases.py` + fixture — контракт memory_* кейсов и реестр evaluator'ов.
