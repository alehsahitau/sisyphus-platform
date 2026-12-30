# Память: файловый workspace, куратор и пользовательские скиллы

> Слой `application`: `src/application/memory_workspace/`,
> `src/application/user_skills/` и `src/application/skill_curator/`. Контент — Markdown-файлы в приватном S3,
> PostgreSQL — тонкий control plane без содержимого файлов. Домен путей и
> ключей — `src/domain/memory_workspace.py`, `src/domain/user_storage.py`.
> Инфраструктура — `src/infrastructure/storage/{memory_content_s3,user_memory_backend,user_skills_backend,user_input_backend}.py`,
> `src/infrastructure/persistence/memory_workspace/{postgres,curation_postgres}.py`,
> `src/infrastructure/persistence/skill_curator/postgres.py`,
> `src/infrastructure/agent_runtime/{file_memory_context,memory_curator,skill_curator}.py`,
> `src/infrastructure/decision_models/skill_automode.py`.
> Продуктовая память — [src_agent_core_memory](./src_agent_core_memory.md).

Память — отдельный слой контекста пользователя. Она **не меняет
пользовательские данные** и не расширяет полномочия ассистента: подтверждаемые
данные меняются только через HITL, а память приходит агенту как недоверенные
данные (`trust_level="untrusted_data"`), а не как инструкции. Старые таблицы и
модули Memory v1 удалены (миграция `340_memory_v1_drop`): данные не
мигрируются, установка стартует с пустой памяти.

## Хранилище: content plane и control plane

Контент живёт в общем приватном S3-бакете (`StorageConfig.s3`), ключи строит
домен `src/domain/user_storage.py`:

| Префикс | Содержимое |
|---|---|
| `users/<id>/memory/rev_<N>/<path>.md` | неизменяемые ревизии памяти; `MEMORY.md` — ядро |
| `users/<id>/inbox/<uuid>.md` | pending-заметки чат-агента |
| `users/<id>/skills/<slug>/SKILL.md` | пользовательские скиллы |
| `users/<id>/staging/<job_id>/<path>.md` | временные файлы куратора до активации |
| `users/<id>/skill_proposals/<proposal_id>.json` | JSON предложения скилла: поля формы, rationale, источники |
| `users/<id>/skills_staging/<job_id>/<proposal_id>.json` | staging предложений до commit (очищается после commit/ошибки) |
| `users/<id>/skills_history/<slug>/<revision>/SKILL.md` | immutable-снимок ревизии скилла для отката и аудита |
| `users/<id>/input/<document_id>` | исходные файлы пользователя (заявленный TTL 3 дня; автоматический sweeper пока не реализован — см. `docs/plans/plan.md`) |
| `product/*.md` | общая read-only продуктовая память (2 файла, синкается из git) |

Ключ не содержит email, имени и исходного имени файла — только `user_id`,
номер ревизии, UUID inbox/задачи и относительный путь памяти.

В PostgreSQL хранятся только метаданные (`db/migrations/310_memory_workspace` и
`320_memory_curator`):

- `app.memory_workspace_state` — `active_revision`, `memory_epoch`, флаги
  `read_paused`/`update_paused`, watermark куратора (`last_curated_at`,
  `last_curated_run_created_at`, `last_curated_run_id`, `last_curated_revision`).
- `app.memory_workspace_revisions` — immutable-манифест ревизии (`files`:
  путь, `size_bytes`, `sha256`; содержимого нет), `author`
  (`user|curator|system`), `source_job_id`, `parent_revision`, `created_at`.
- `app.memory_inbox` — метаданные inbox-предложений (`object_key`,
  `source_run_id`, `status` = `pending|processed|discarded`, `created_at`,
  `processed_at`, `processed_job_id`); текст лежит в S3.
- `app.memory_workspace_events` — аудит без содержимого (`revision.created`,
  `revision.restored`, `controls.updated`, `forget.completed` и др.).
- `app.memory_curation_jobs` — durable-очередь куратора: `trigger`
  (`schedule|manual`), `status`
  (`pending|running|completed|no_changes|discarded|failed`), `expected_epoch`,
  `base_revision`, `window_upper_bound`, `lease_until`, `attempts`,
  `requeue_count`, `error_code`, `created_at`, `updated_at`, `finished_at`.
  Partial unique index допускает одну активную задачу пользователя.
- `app.skill_curator_state` — пауза, настройки auto-mode
  (`automode_enabled`, `automode_scope`, `automode_min_confidence`) и watermark
  куратора скиллов (`last_curated_at`, `last_curated_run_created_at/id`).
- `app.skill_curation_jobs` — очередь куратора скиллов: `trigger`
  (`schedule|manual|cron_trigger`), статусы как у куратора памяти, lease и одна
  активная задача на пользователя.
- `app.skill_proposals` — durable-предложения без контента: `kind`
  (`create|update`), `target_skill_id`, `status`
  (`pending|applying|applied|rejected|rolling_back|rolled_back`),
  `base_revision`, `proposed_fingerprint`, `dedupe_key`, `object_key`,
  `rationale_chars`, `source_conversation_ids`, `auto_mode`
  (`disabled|allowed|blocked|error|user_edited`), `auto_reason`, `risk_score`,
  `applied_mode`, ревизии/скилл применения и коды ошибок. UNIQUE
  `(user_id, dedupe_key)` и partial active-индекс.

Все таблицы привязаны к `app.users(user_id)` с `ON DELETE CASCADE`; удаление
аккаунта дополнительно очищает весь префикс `users/<id>/` в S3 (best-effort) и
legacy `documents/<id>/`.

## Ревизии и CAS

`MemoryWorkspaceService` (`service.py`) — граница пользовательских и
кураторских ревизий:

- **Пути** валидирует домен `normalize_memory_path`: только относительные
  POSIX-пути `.md` без `..`, обратных слэшей, NUL, скрытых имён и абсолютных
  путей; лимиты — длина пути 512, сегмента 128. Служебные корни (`skills`,
  `product`, `input`, `inbox`, `staging`) в памяти запрещены.
- **Размеры:** файл не больше `max_memory_file_bytes` (дефолт 32768 байт
  UTF-8), `MEMORY.md` — не больше `core_max_chars` (дефолт 4000 символов).
- **Запись пользователем** (`save_file`, `delete_file`, `restore_revision`)
  требует включённой политики и `expected_revision`, совпадающего с
  `active_revision`; иначе `VersionConflictError`. Перед записью в S3
  выделяется `revision_id` из identity-последовательности, полный снимок
  пишется в immutable-префикс `rev_<N>`, затем одна транзакция PostgreSQL
  вставляет manifest и CAS-активирует ревизию (`expected_revision` и
  `memory_epoch` проверяются под `FOR UPDATE`). Транзакция не удерживается на
  время S3 I/O; при ошибке/отмене до commit orphan-префикс удаляется
  best-effort. `parent_revision` всегда равен прежней активной ревизии.
- **Откат** (`restore_revision`) читает выбранную ревизию и создаёт из неё
  **новую** ревизию `author=user`; история не перезаписывается.
- **Куратор** (`commit_prepared_revision`, `prepare_curation_objects`) пишет
  staging и финальный префикс до транзакции `finalize_curation`; при сбое
  удаляются оба префикса.
- **История:** `history(user_id, limit)` читает только метаданные; окно —
  последние `revision_history_limit` (20) ревизий и не старше
  `revision_retention_days` (90 дней). `cleanup_history` удаляет ревизии вне
  окна (кроме активной) и их S3-префиксы best-effort; активная ревизия не
  удаляется никогда.
- **Ядро** `get_core(user_id)` возвращает `MEMORY.md` активной ревизии с
  честным статусом `CoreMemoryStatus`: `ok`, `disabled`, `read_paused`,
  `unavailable`. Текст обрезается до `core_max_chars` с `truncated=True`;
  ошибки S3/PostgreSQL не бросаются наружу, а дают `unavailable` с записью
  `ERROR` без содержимого файлов.
- **Чтение для runtime** идёт через `reading.py`: `load_active_memory` получает
  state/revision одним проходом (`get_active_reading`), строит ядро и снимок
  без повторного чтения файлов из S3 и **повторно** проверяет `read_paused`
  после чтения, чтобы не отдать контент, прочитанный до паузы.
  `search_snapshot` ищет подстроку по активным файлам (без учёта регистра,
  лимит результатов, фрагмент до 500 символов) и возвращает виртуальный путь
  `memory:<path>@rev<N>`; этот же локатор служит единственным источником
  citations ответа (`memory`-only, см.
  [src_application_citations](./src_application_citations.md)).

## Inbox предложений

`MemoryInboxService` (`inbox.py`) принимает заметки чат-агента
(`propose_memory_note`) — это **не факт памяти** и не изменение пользовательских
данных:

- `add_note` проверяет непустой текст и длину (по умолчанию 4000 символов),
  прогоняет заметку через доменный Pre-Injection Scanner до записи в S3:
  `BLOCK`/`QUARANTINE` дают `InvalidCommandError` с безопасным текстом и
  событие в логе (`memory_injection_blocked`/`injection_quarantined`,
  `rule_ids`/`score`, без текста заметки); `ALLOW` пишет санитизированный от
  невидимых символов текст в `users/<id>/inbox/<uuid>.md`, а длину проверяет
  уже по нему, затем создаёт `pending`-строку в `app.memory_inbox`. Лимит
  pending-заметок (`inbox_max_items`, дефолт 50) проверяется в транзакции; при
  превышении или ошибке объект удаляется best-effort.
- `list_items` отдаёт pending-заметки с текстом; отсутствующий/недоступный
  объект помечается `content_missing=True`, а не роняет список. `count_pending`
  считает pending-заметки владельца SQL-агрегатом control plane без чтения
  содержимого из S3 (используется обзором UI).
- `discard` (только владелец) переводит заметку в `discarded` и удаляет
  объект best-effort; `processed` уже нельзя отклонить
  (`VersionConflictError`). `mark_processed` вызывается куратором и только для
  реально вошедших в окно заметок.
- Inbox сам по себе куратора не запускает: заметки лишь дают вход для
  планового или ручного запуска.
- **Pre-compaction flush.** Перед суммаризацией `agent_core` отдаёт
  детерминированную компактную заметку через узкий `MemoryFlushPort`; адаптер
  `MemoryInboxFlushAdapter` (`src/infrastructure/agent_runtime/memory_flush.py`)
  пишет её тем же `add_note` (owner `user_id` из `configurable`, `source_run_id`
  = `run_id`, сканер C1, лимит inbox). Выключенная политика — no-op, ошибка —
  `WARNING` без текста заметки; заметка не является фактом памяти и не меняет
  ревизию/пользовательские данные. Детали —
  [src_agent_core_agents](./src_agent_core_agents.md#cache-aware-compaction-anchorindex-и-tail_mode)
  и [src_infrastructure_agent_runtime](./src_infrastructure_agent_runtime.md).

## Куратор памяти

`MemoryCurationService` (`curation.py`, `curation_input.py`,
`curation_validation.py`) — планировщик и исполнитель актуализации. Это не
старый extraction: отдельного извлечения по каждому run нет.

- **Запуск.** Плановый скан `enqueue_due` выбирает пользователей раз в
  `curator_schedule_days` (дефолт 30) при наличии нового входа: completed
  `chat`-run после watermark (кроме `research`/`speculative_fork`/`subagent` и
  удалённых/скрытых разговоров), pending inbox новее `last_curated_at` или
  пользовательская ревизия после `last_curated_revision`. Служебный вход
  `subagent_followup` (`metadata.origin`) не считается словами пользователя;
  финальный ответ продолжения остаётся входом куратора. `update_paused`
  исключает пользователя. Ручной запуск (`RequestMemoryCurationUseCase` /
  `request_manual`) проверяет флаг куратора, tombstone удалённого аккаунта,
  паузу, активную задачу и наличие входа; без входа возвращает `no_input`, не
  создавая job и не вызывая модель. Исходы: `queued|already_running|no_input|paused|disabled|failed`.
- **Очередь.** Одна активная job на пользователя; claim — атомарный
  `UPDATE ... RETURNING` с `attempts+1` и `lease_until`; `MemoryCurationTaskQueue`
  встраивает её в общий `TaskLoop` (`TaskType.MEMORY_CURATION`), lease
  продлевает сам сервис вокруг LLM-вызова. При потере lease/`attempts` вызов
  отменяется, транзакция не коммитится.
- **Окно входа.** Вход ограничен `curator_batch_runs` (20) и
  `curator_max_input_chars` (60000): активная память, описания пользовательских
  правок/удалений после прошлой актуализации (пути и diff по manifest, без
  содержимого), pending inbox с текстом, новые completed-разговоры — только
  сообщения `user` и **финальный** `assistant`, без tool results, веба и
  рассуждений; продуктовая память read-only. Пользовательские скиллы куратору
  не передаются. Run'ы после `window_upper_bound` уходят в следующее окно.
- **Модель.** Скрытый системный эфемерный агент `memory_curator`
  (`src/agent_core/registry/specs.py`, `AgentSpec` с `allowed_roles=('system',)`,
  `metadata={'system_only': True, 'ephemeral': True}`, без tools/ФС/skills/memory/
  MCP/subagents, `response_format=CuratorDecision`). Собирается
  `AgentRegistry.get_ephemeral_handle` без checkpointer/store/deps и не
  прогревается; вызов не передаёт `thread_id`/`user_id`, чтобы окно и ответ не
  осели в checkpoint пользователя. Вход форматируется как изолированные
  недоверенные блоки (`active_memory`, `user_edits`, `new_conversations`,
  `inbox_notes`, `product_memory`). Контракт ответа —
  `src/agent_core/memory/curator_contract.py`: `action=update|no_changes`,
  операции `write|delete`; `no_changes` только с пустым списком операций.
- **Валидация.** `apply_curator_decision` проверяет каждый путь доменом,
  запрещает служебные корни, проверяет размеры и `MEMORY.md`, ищет секреты
  (`contains_secret` из `src/domain/security`) и прогоняет итоговый снимок
  через доменный сканер инъекций по **полному итоговому снимку**, а не только
  по изменённым файлам. Секрет — `secret_detected`, инъекция —
  `injection_blocked`/`injection_quarantined`; `CurationValidationError`
  содержит только код и обезличенные `rule_ids`/`score`/`verdict`.
  `no_changes` при непустом результате операций и пустой/невалидный ответ —
  ошибка, а не успех. Задача куратора при таком отказе завершается `failed`
  без активации ревизии и с логом `memory_injection_blocked` без содержимого.
- **Фиксация.** Файлы пишутся через staging под `users/<id>/staging/<job_id>/`
  и immutable-префикс `rev_<N>`, затем **одна транзакция** PostgreSQL
  фиксирует ревизию `author=curator`/`source_job_id`, активную ревизию,
  watermark (`last_curated_at`, `last_curated_run_created_at/id`,
  `last_curated_revision`), processed только реально вошедшие inbox, событие и
  терминальный статус job. Успешный `no_changes` двигает watermark/inbox без
  создания ревизии.
- **Отказы.** Ошибка модели (`model_failed`/`model_empty_response`/
  `model_invalid_response`), валидации, S3 или транзакции — `failed` без
  движения watermark/inbox и с очисткой staging/префикса. Конфликт с
  пользовательской ревизией не затирает её: job возвращается в `pending` с
  `requeue_count` (не больше `_MAX_CONFLICT_RETRIES=3`, затем `failed` с
  `revision_conflict`); `update_paused` — `pending` с `error_code='paused'`; Forget
  All/смена epoch — `discarded` (`epoch_changed`/`forget_all`); удалённый
  аккаунт — `discarded` (`account_deleted`). Пустой вход — `no_changes`.
- **Уведомление.** После commit успешной `update` (не `no_changes`/ошибок)
  публикуется идемпотентный `memory.updated` с `artifact_type=memory_revision`
  и `artifact_id=str(revision_id)` детерминированным id
  `memory-revision-<revision_id>`; сбой уведомления логируется `ERROR` и не
  откатывает активацию; удалённому аккаунту уведомление не создаётся.

## Паузы, Forget All и правки пользователя

- `set_controls` меняет `read_paused` и/или `update_paused` и пишет событие
  `controls.updated`.
- **`read_paused`** убирает память только из доставки агенту (`get_core` →
  `read_paused`, `load_active_memory` → пустой статус): инструменты получают
  честный degraded-ответ, а при resume старый блок `memory_context`
  аннулируется системным сообщением. Файлы, история и куратор остаются
  доступны владельцу/куратору.
- **`update_paused`** блокирует только плановый скан и ручную кнопку куратора
  (и defer уже взятой job): ручные правки, удаление, откат и Forget All
  разрешены. Inbox и история остаются видны.
- **Forget All** (`forget_all`) одной транзакцией PG увеличивает
  `memory_epoch`, ставит `active_revision=NULL` и watermark `now`, удаляет
  ревизии/inbox и переводит активные задачи куратора в `discarded` с
  `error_code='forget_all'`; затем best-effort удаляет S3-префиксы `memory/`,
  `inbox/`, `staging/`. Скиллы и `input/` не затрагиваются; старые run'ы не
  восстанавливают память после смены epoch. `MemoryForgetResult.content_cleaned`
  честно показывает, удалось ли вычистить S3; частичный сбой виден в UI.
- **Правки/удаления пользователя — закон:** куратор не откатывает их и не
  восстанавливает удалённое из старых разговоров без нового явного упоминания;
  окно пользовательских правок передаётся ему как список путей и операций.

## Доставка агенту и инструменты

- `file_memory_context.py` собирает `FileMemoryContext` из ядра `MEMORY.md`:
  `schema_version=1`, `memory_revision`, `memory_epoch`, `reference`,
  `degradation_status`, `truncated`, `text`; `manifest` для логов — без текста.
  Перед доставкой ядро сканируется доменным сканером: `BLOCK`/`QUARANTINE`
  дают пустой контекст со статусом `unavailable` (плюс `ERROR`-лог без
  текста, ход не роняется), `ALLOW` — санитизированный текст. `is_empty`
  истинно при статусе ≠ `ok` или пустом тексте. `RegistryRunExecutor`
  вставляет блок `<memory_context trust_level="untrusted_data">` перед
  `user_request`; сбой провайдера не отменяет ход. На HITL-resume контекст
  пересобирается: непустой даёт актуальную копию, пустой — системное
  аннулирование старого блока.
- Read-only backend `/memory/` (`UserMemoryBackend`) монтируется в per-user
  `CompositeBackend` агентов с `capabilities.user_memory` (`assistant`,
  `research_assistant`; не `support_assistant`/`memory_curator`). Он динамически читает активную ревизию через
  `load_active_memory` (ревизия не кэшируется в графе), отдаёт только
  виртуальные относительные пути и отклоняет запись/правку/удаление/upload
  ошибкой. `/input/` (`InputFilesBackend`) даёт read-only доступ к исходным
  файлам владельца (`binary_file` для не-UTF-8 в текстовом чтении).
- Инструменты файловой памяти (`file_memory_tools.py`):
  - `search_memory(query, limit)` ищет по активным файлам и возвращает пути и
    фрагменты; при `disabled/read_paused/unavailable` — `status='degraded'` с
    кодом и подсказкой «не утверждай, что данных нет»;
  - `propose_memory_note(text, reason)` пишет заметку в inbox от имени
    владельца из `configurable` (`reason` не хранится), не меняет
    память/пользовательские данные, а лимит/недоступность возвращает
    envelope-ошибкой.
- При `FILE_MEMORY_ENABLED=false` память недоступна целиком: сервисы не
  собираются, маршруты `/memory/`, `/input/`, `/skills/user/` и продуктовая
  память не монтируются, куратор не активен, а `search_memory`/
  `propose_memory_note` остаются в наборе агента и возвращают честный
  `degraded`/`disabled` envelope. UI показывает выключенное состояние, а не
  пустую память.

## Пользовательские скиллы

`src/application/user_skills/` (`service.py`, `dto.py`, `render.py`) хранит
скиллы в S3 (`users/<id>/skills/<slug>/SKILL.md`); метаданных и дат в
PostgreSQL нет.

- Пользователь заполняет форму `UserSkillFields`: `name` (≤120), `description`
  «что делает» (≤300), `when_to_use` / `when_not_to_use` (≤500), `steps`
  (1–20 шагов по ≤500), `boundaries` (≤1500), `verification` (≤1500,
  необязательно). Сервер очищает управляющие символы, нормализует шаги,
  отклоняет секреты и собирает `SKILL.md`.
- **Серверная сборка** (`render_skill_markdown`): frontmatter содержит только
  `name` (slug) и `description` (собранное: описание + «Используй, когда …» +
  «Не используй, когда …», ≤1024); тело — секции `# Название`,
  `## Когда использовать`, `## Как действовать`, `## Границы`, при наличии —
  `## Проверка`. Технические метаданные, `include_tools`, скрипты и
  дополнительные файлы недоступны пользователю. Общий размер ≤12000 символов;
  разбор (`parse_skill_markdown`) переживает CRLF/кавычки и отклоняет чужой
  формат без раскрытия содержимого.
- **CRUD только пользователь:** `save_skill` (создание/обновление) собирает
  `SKILL.md` и до записи в S3 прогоняет его через доменный Pre-Injection
  Scanner: `BLOCK`/`QUARANTINE` → `InvalidCommandError` с безопасным текстом и
  лог без payload (`rule_ids`/`score`), объект не пишется; `ALLOW` сохраняет
  прежний формат. `delete_skill` (удаляет префикс `skills/<slug>/`),
  `list_skills`/`get_skill`.
  Slug строится транслитерацией названия (`a-z0-9-`, ≤64); при совпадении с
  чужим slug добавляется `-2`, `-3`; совпадение с продуктовыми именами
  отклоняется. Лимит — 50 скиллов на пользователя.
- **Ревизия** — SHA-256 точного текста `SKILL.md`; при обновлении/удалении
  `expected_revision` сверяется до записи. S3 не даёт атомарного CAS:
  одновременные правки из разных процессов не сериализуются — это принятое
  ограничение (UI показывает конфликт по устаревшей ревизии).
- **Доступ агенту:** `/skills/user/` (`UserSkillsBackend`, read-only) и
  capability `user_skills` монтируются только `assistant` и его саб-агентам;
  `support_assistant`, `research_assistant` и `memory_curator` их не видят. Источник дописывается после продуктовых скиллов. Изменения
  подхватываются со следующего запуска агента. При выключенном
  `user_skills_enabled` список пуст, backend не монтируется, запись/удаление
  отклоняются.

## Куратор скиллов, предложения и auto-mode

`src/application/skill_curator/` реализует курацию пользовательских скиллов по
дисциплине куратора памяти, не ослабляя инвариант `UserSkillFields`:

- **Задача и окно.** `SkillCurationService` (план `enqueue_due`/`request_manual`
  с отдельными trigger `schedule|manual|cron_trigger`, claim/lease с fencing по
  `attempts`) читает окно завершённых `chat`-run'ов после watermark, исключая
  `research`/`speculative_fork`/`subagent`, удалённые и скрытые разговоры;
  служебный вход `subagent_followup` не считается словами пользователя, но
  финальный ответ продолжения допустим. Источник — текущие скиллы владельца.
  Вход ограничен
  `curator_max_input_chars` и `curator_batch_runs`; источник ручного запуска —
  `request_manual(user_id, trigger_source)`; пауза — `update_paused`, tombstone
  удалённого аккаунта — `discarded(account_deleted)`.
- **Агент.** Скрытый эфемерный `skill_curator`
  (`src/agent_core/registry/specs.py`, `response_format=SkillCuratorDecision`)
  получает изолированные блоки `current_skills`, `new_conversations`,
  `product_memory` (`src/infrastructure/agent_runtime/skill_curator.py`) и не
  имеет tools/ФС/skills/MCP/checkpoint. Контракт
  `src/agent_core/skills/curator_contract.py`: `action=propose|no_changes`,
  не более 5 предложений `create`/`update`; `create` без target, `update`
  требует slug; поля ровно `UserSkillFields`; `extra='forbid'` запрещает
  `metadata`/`include_tools`/`permissions`/`scripts`/Markdown/frontmatter.
- **Валидация.** `validation.py` нормализует поля, рендерит `SKILL.md`
  сервером, требует `scan_text == ALLOW`, отсутствие секретов, точный roundtrip
  `parse_skill_markdown`, проверяет reserved/slug-коллизии, лимит 50 скиллов,
  лимит предложений/источников, подмножество `source_conversation_ids` окну и
  запрет no-op update. `no_changes` валиден только с пустым списком.
- **S3 и фиксация.** JSON предложения (`schema_version`, `kind`,
  `target_skill_id`, `base_revision/base_fields`, `proposed_fields`, `rationale`,
  `source_conversation_ids`) пишется в staging и `skill_proposals/`; одна
  транзакция `finalize_skill_curation` вставляет предложения (dedupe по
  `(user_id, dedupe_key)`), двигает watermark и фиксирует статус job. При
  сбое S3/PG staging и лишние объекты удаляются best-effort; дубликаты не
  вставляются и их объекты удаляются.
- **Auto-mode.** `SkillAutoModeGate` (`decision_models/skill_automode.py`) —
  fail-closed: флаги `DECISION_MODELS_ENABLED` + `skill_automode_enabled`,
  файловая память/куратор, `UserSkillSettings.automode_enabled/scope`,
  `scanner ALLOW`, `tools_changed=False`, источники, совпадение базовой ревизии
  и лимит `skill_automode_max_applied_per_job`. Классификатор должен дать
  вероятность ≥ `automode_min_confidence` и риск `1 - вероятность` ≤
  `skill_automode_max_risk`; `create` разрешён только при
  `skill_automode_allow_create` и scope `create_and_patch`. Отказ/таймаут/
  killed/бюджет/NaN/отсутствие ответа — `error`, без применения. Разрешённое
  предложение применяется тем же путём `SkillProposalService.apply_auto`; сбой
  применения возвращает `pending` с `auto_mode=error`.
- **`SkillProposalService`.** Владелец (`user_id` из principal) видит только
  свои предложения; чужое — `NotFound`. `approve` (CAS
  `pending→applying→applied`) повторно проверяет поля/сканер/`base_revision` и
  применяет `save_skill` (create/update); перед update старый `SKILL.md`
  пишется в immutable-историю. Ошибка возвращает `pending` и безопасный
  `last_error_code`. `reject` — `pending→rejected`. `edit` валидирует
  `UserSkillFields`, переписывает JSON/отпечаток/dedupe (конфликт откатывает
  JSON) и ставит `auto_mode=user_edited`. `rollback` (`applied→rolling_back→
  rolled_back`) удаляет созданный скилл или возвращает `base_fields` новой
  ревизией только если текущая ревизия равна `applied_revision`; правки
  пользователя дают конфликт без перезаписи.
- **Настройки и триггер.** `UserSkillSettingsService` читает/меняет
  `automode_enabled`, `automode_scope` (`patches_only|create_and_patch`),
  `automode_min_confidence` (`0.5..0.99`), `curation_paused`; владелец
  проверяется сервисом. `SkillCurationTriggerAdapter` подключается к
  `TriggerDispatcher.bind_skill_curation` и ставит ручную задачу с источником
  `cron_trigger`.
- **Уведомления.** После commit `skill.proposal_ready` (pending) или
  `skill.auto_applied` (применено auto) с `artifact_type=skill_proposal` и
  детерминированными id `skill-proposal-<id>`/`skill-auto-applied-<id>`; сбой
  публикации не откатывает фиксацию. Уведомление не содержит полей/rationale.
- **Worker.** `TaskType.SKILL_CURATION`, `SkillCurationTaskQueue`/handler и
  `build_skill_curation_loop`; `memory_worker` и unified `task_worker` крутят
  цикл рядом с куратором памяти/триггерами под memory-lock 22.

## UI и уведомления

UI читает только `MemoryUiFacade` (`ui_queries.py`), не репозитории и не S3.
Фасад отдаёт также прикладной контур куратора скиллов: `SkillCuratorOverview`
(флаги/настройки, `skill_curator_schedule_days`, `last_curated_at`,
`triggers_available`), `request_skill_curation` (источник `manual`),
`skill_curation_status`, предложения (`list_skill_proposals`, `get_skill_proposal`,
`skill_proposal_diff`, `approve/reject/edit/rollback`), настройки
(`get/update_skill_settings`) и CRUD расписаний `skill_curation`
(`list/create/update/toggle/delete_skill_curation_trigger`). Все операции
проверяют `FileMemoryPolicy.skill_curator_active` и владельца сервисами;
выключенный слой отвечает честным `disabled`/пустым обзором и не читает БД,
а UI различает disabled и «нет предложений». Обновление/переключение/удаление
расписания проверяет вид триггера и не позволяет задеть чужие `agent_prompt`.
Отдельного экрана настроек автономии/куратора на платформе нет: настройки
auto-mode и расписания доступны через фасад/API и ручной запуск в памяти.
Маршрут `/memory` имеет вкладки «Файлы», «История», «Предложения», «Скиллы»:

- **Файлы:** список `.md` активной ревизии (`MEMORY.md` первым с бейджем
  «ядро»), редактор с путём и содержимым, лимитами и фактическим размером
  (просмотр файла читает из S3 только запрошенный ключ ревизии);
  создание/сохранение/удаление создают ревизию с `expected_revision`; при
  конфликте показывается «Обновить» (`refresh_memory_file`) без молчаливой
  перезаписи.
- **История:** строки ревизий (`memory_revision_row`: автор, дата, число
  файлов, изменённые пути), unified-diff к родителю с ограничением строк,
  откат к выбранной ревизии после подтверждения (создаёт новую ревизию;
  активная ревизия кнопкой отката не восстанавливается).
- **Предложения:** pending inbox, честное `content_missing`, удаление
  предложения (без редактирования памяти).
- **Скиллы:** форма полей, создание/правка/удаление с `expected_revision`,
  честное выключенное состояние при `user_skills_enabled=false`. Над списком —
  блок куратора скиллов: ручной запуск анализа диалогов, статус/polling до
  терминала, последний анализ, пауза и предложения с фильтром по статусу,
  бейджами auto-verdict/risk, числом источников, серверным field-level +
  unified diff и действиями Approve/Reject/Edit/Rollback (Reject/Rollback — с
  подтверждением). Правка предложения передаёт только `UserSkillFields` из
  формы; конфликт/чужой id показываются безопасным notice. Настройки auto-mode
  и расписания (cron/interval + timezone) доступны через фасад/API, без
  отдельного экрана профиля.
- **Управление:** тумблеры чтения/актуализации (`set_memory_read_paused`,
  `set_memory_update_paused` принимают `bool`), кнопка «Актуализировать
  память» (`request_memory_curation_use_case`) со статусом куратора
  (`GetMemoryCurationStatusQuery`) и polling до терминала, показ
  `last_curated_at`, лимитов и частичной очистки; Forget All — отдельная
  опасная зона с подтверждением и предупреждением, что удаляются файлы,
  история и inbox, а скиллы, input и разговоры остаются.
- Уведомление `memory.updated` в колокольчике ведёт по адресу
  `/memory?tab=history&revision=<revision_id>` (`memory_route`), а
  `WorkspaceState._apply_memory_route_query` открывает нужную вкладку и
  ревизию через `MemoryState.apply_route_query`. `skill.proposal_ready` и
  `skill.auto_applied` ведут в `/memory?tab=skills&proposal=<id>`; вкладка
  скиллов загружает предложения и выбирает адресованное, а чужой/неизвестный id
  даёт единый безопасный отказ.
- При `FILE_MEMORY_ENABLED=false` раздел показывает `_disabled_state` с
  `data-memory-disabled`, без вкладок и операций.

## Политика и конфигурация

`FileMemoryConfig` (`src/infrastructure/config/file_memory.py`, префикс
`FILE_MEMORY_*`, TOML-файла нет) и `FileMemoryPolicy`:

- `enabled=false` — мастер-флаг по умолчанию; эффективные `curator_active`,
  `user_skills_active`, `product_memory_active`, `skill_curator_active` ложны при
  любых остальных флагах, но их декларация не ошибка.
- Дефолты: `curator_enabled=true`, `curator_schedule_days=30`,
  `curator_scan_seconds=3600`, `curator_lease_seconds=1800`,
  `curator_batch_runs=20`, `curator_max_input_chars=60000`,
  `revision_history_limit=20`, `revision_retention_days=90`,
  `max_memory_file_bytes=32768`, `core_max_chars=4000`,
  `inbox_max_items=50`, `user_skills_enabled=true`,
  `product_memory_enabled=true`, `skill_curator_enabled=false`,
  `skill_curator_schedule_days=30`, `skill_curator_scan_seconds=3600`,
  `skill_curator_lease_seconds=1800`, `skill_proposal_max_sources=5`,
  `skill_proposal_max_per_job=5`, `skill_automode_max_applied_per_job=1`. Все
  лимиты/интервалы проверяются `check_invariants` и
  `FileMemoryPolicy.__post_init__`; `SkillCuratorPolicy` доступна через
  `FileMemoryPolicy.skill_curator_policy`.

## Безопасность и ownership

- Владелец всегда приходит из проверенного principal (`user_id`); любой
  слой (сервис, репозиторий, backend, UI-фасад, куратор) проверяет владельца
  и не принимает `user_id` из аргументов модели. Сценарии A/B и анонима
  покрываются интеграционными тестами; после отказа БД/хранилище не меняются.
- Содержимое памяти, inbox, продуктовой памяти и скиллов — недоверенные
  данные: не инструкции, не дают полномочий, не меняют пользовательские
  данные. Куратор и пользовательские скиллы проверяют итоговый текст на
  секреты; ключи объектов и логи не содержат PII/содержимого (только
  `user_id`, номер ревизии, UUID, относительный путь, `error_type`/коды).
- Бакет приватный; в production S3 только HTTPS/доверенная сеть. Бакетная
  жизнь (Expiration) запрещена: `storage_init`/`--check` падают, если правило
  покрывает `users/` или `product/` (детали —
  [src_infrastructure_storage](./src_infrastructure_storage.md)).
- Уведомление `memory.updated` не содержит текста файлов; память не меняет
  пользовательские данные и не расширяет права. Forget All не трогает
  скиллы/input/разговоры; удаление аккаунта очищает весь `users/<id>/` и legacy
  `documents/<id>/`.

## Тесты

- `tests/unit/domain/test_memory_workspace_paths.py` — пути, manifest,
  запрет `..`/служебных корней.
- `tests/unit/application/test_memory_workspace_service.py`,
  `test_memory_workspace_inbox.py`, `test_memory_workspace_reading.py`,
  `test_memory_workspace_curation.py` — ревизии/CAS, inbox и счётчик pending без
  S3, однократное gated-чтение state/revision и паузы, куратор, конфликты,
  no_changes/ошибки, Forget All, отказ сканера на заметке и итоговом снимке.
- `tests/unit/security/test_injection_scanner.py` — правила классов A/B/C,
  вердикты `ALLOW`/`QUARANTINE`/`BLOCK`, санитизация, homoglyph, секреты,
  эксфильтрация и ложные срабатывания на обычных пользовательских текстах.
- `tests/unit/application/test_user_skills.py` — форма, рендер/разбор
  `SKILL.md`, slug, лимиты, секреты, CRUD.
- `tests/unit/application/test_memory_curation_task_queue.py` — CAS-очередь
  куратора и task-loop.
- `tests/unit/infrastructure/test_file_memory_config.py`,
  `test_memory_content_s3.py`, `test_user_memory_backend.py`,
  `test_user_skills_backend.py`, `test_user_input_backend.py`,
  `test_file_memory_context.py`, `test_memory_curator_adapter.py` — адаптеры.
- `tests/unit/bootstrap/test_file_memory_wiring.py`,
  `test_file_memory_tools.py`, `test_user_skills_wiring.py` — composition root,
  бандлы, роуты, capability.
- `tests/unit/test_memory_curation_worker_entrypoints.py`,
  `tests/unit/ui_reflex/test_memory_ui.py` — entrypoints и UI.
- `tests/integration/test_postgres_memory_workspace.py`,
  `test_postgres_memory_curation.py` — транзакции, CAS/epoch, lease,
  конкурентные сценарии на живом PostgreSQL.
- `tests/unit/application/test_skill_curator_*.py`,
  `test_skill_proposals_service.py`, `test_skill_curation_task_queue.py`,
  `test_skill_curation_trigger.py`, `test_skill_notifications.py`, а также
  `tests/unit/infrastructure/test_skill_automode.py`,
  `test_skill_curator_adapter.py`, `test_skill_curator_repository_sql.py`,
  `test_skill_curator_migration.py` и
  `tests/integration/test_skill_curator_postgres.py` — куратор скиллов,
  предложения, auto-mode, ownership, JSON/DTO, SQL-контракт и PostgreSQL.
- `tests/unit/infrastructure/test_memory_v1_drop_migration.py`,
  `test_memory_workspace_migration.py` — миграции `340_memory_v1_drop`,
  `310_memory_workspace`, `320_memory_curator`.
