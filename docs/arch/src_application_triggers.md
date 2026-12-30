# `src/application/triggers` — пользовательские триггеры

> Слой `application` (+ доменные `src/domain/schedule.py`, `src/domain/trigger.py`).
> Хранилище — `app.user_triggers` и `app.trigger_runs`; расписание считается
> чистым Python без `croniter`; запуск — durable run с
> `execution_class='scheduled'`.

## Модель

- `UserTrigger`: владелец, название, вид (`agent_prompt`, `skill_curation`,
  `memory_curation`, `research_digest`), тип расписания (`cron`, `interval`,
  `event`), `timezone`, `max_runs_per_day`, `payload_json`, состояние
  (`enabled`, `next_fire_at`, `last_fired_at`, `last_status`,
  `consecutive_failures`).
- `TriggerRun`: идемпотентная запись срабатывания по
  `(trigger_id, scheduled_for)`; статусы `started`, `completed`, `failed`,
  `awaiting_decision`, `skipped_budget`, `skipped_paused`, `deferred`.
- `TriggerPayload` валидируется по виду: `agent_prompt` требует `agent_id`,
  `prompt_template`, опциональные `attached_skill_slugs`, `conversation_mode`
  (`dedicated`/`new`) и булев `webhook_enabled` (по умолчанию `False`, явный
  opt-in владельца на входящие webhook-события); `research_digest` — `title` и
  `question_template`/`prompt_template`; `skill_curation`/`memory_curation` —
  пустой payload; событийные триггеры дополнительно принимают `stale_days` и
  `min_completed`. Шаблоны допускают только `{date}` и `{trigger_name}`;
  подстановка литеральная, без `eval` и доступа к атрибутам. Секреты в payload
  не хранятся; логи не содержат ни payload, ни промпт.

## Расписание

- Cron: 5 полей (`minute hour day month weekday`), `*`, списки, диапазоны,
  шаги, имена месяцев/дней, `7` как воскресенье; минимальный интервал между
  срабатываниями — 15 минут (валидируется на опорном окне). Время считается в
  `ZoneInfo` часового пояса триггера: несуществующее локальное время при
  переходе на летнее время пропускается, неоднозначное при обратном переходе
  детерминированно выбирается первым вхождением (`fold=0`).
- Interval: `interval_seconds >= 900`; следующее срабатывание — `after +
  interval`.
- Event: `next_fire_at` всегда `NULL`, событие проверяется на тике с дебаунсом
  15 минут. Поддержаны платформенные события, в том числе `run.completed_batch`
  (завершённые не-`scheduled` run'ы владельца после `last_fired_at`);
  неподдерживаемый `event_type` отклоняется валидацией. Продуктовые события
  источника на платформе отсутствуют.

## CRUD и владение

`UserTriggerService` (и use cases `CreateTriggerUseCase`,
`UpdateTriggerUseCase`, `ToggleTriggerUseCase`, `DeleteTriggerUseCase`,
`ListTriggersQuery`, `GetTriggerQuery`) принимают `user_id` только из
проверенного principal. Чужой триггер не читается, не изменяется и не
удаляется (ответ `NotFoundError`, без раскрытия существования). Лимит — 50
триггеров на пользователя; `max_runs_per_day` — 1..96; при включении
пересчитывается `next_fire_at`, серия ошибок сбрасывается.

## Планировщик и диспетчеризация

`TriggerScheduler.tick()` каждые ~15 секунд (единственный владелец —
memory-lock 22 в `memory-worker` или unified `task-worker`; run-worker
планировщик не запускает):
1. Сверяет активные срабатывания с `app.runs`: `awaiting_decision` → статус
   `awaiting_decision` и идемпотентное уведомление
   `trigger.awaiting_decision`; терминал `completed` сбрасывает
   `consecutive_failures`, `failed/degraded/interrupted/cancelled` —
   `failed` и инкремент; при 5 подряд ошибках триггер выключается и
   публикуется `trigger.paused_failures`.
2. Забирает due-триггеры через `claim_due` (`SELECT ... FOR UPDATE SKIP
   LOCKED`).
3. Считает суточную квоту по локальному дню `timezone`; превышение даёт
   `skipped_budget` и идемпотентное `trigger.budget_exhausted` за день.
4. Вставляет срабатывание идемпотентно по `(trigger_id, scheduled_for)` и
   вызывает `TriggerDispatcher`.

`TriggerDispatcher`:
- `agent_prompt` — `AcceptTurnUseCase` с `execution_class='scheduled'`,
  `idempotency_key='trigger:<trigger_id>:<scheduled_for.isoformat()>'`,
  `thread_id == conversation_id`, выбор агента из `modes`; разговор
  `dedicated` (стабильный id по триггеру) или `new`; секреты подтягиваются
  серверным приёмом через Secret Vault. Занятый разговор → `deferred`.
- `memory_curation` — `RequestMemoryCurationUseCase`; выключенный куратор —
  `skipped_paused`.
- `research_digest` — `StartResearchTaskUseCase`; отказ — `failed`.
- `skill_curation` — узкий порт `SkillCurationEnqueuePort`;
  `SkillCurationTriggerAdapter` ставит ручную задачу курации с источником
  `cron_trigger` через `SkillCurationService.request_manual` и возвращает
  `job_id` для `queued`/`already_running`. Куратор выключен/на паузе или
  отсутствует — `failed(skill_curation_unavailable)`; порт подключается в
  composition root через `TriggerDispatcher.bind_skill_curation`.

После срабатывания `next_fire_at` сдвигается от `max(scheduled_for, now)`, а
`last_fired_at`/`last_status` обновляются в той же транзакции, что и статус
срабатывания.

## Входящие webhook-события (`POST /api/v1/webhooks/triggers/{trigger_id}`)

`FireTriggerWebhookUseCase` (HTTP-граница `src/ui_reflex/api/writes/webhooks.py`,
поле контейнера `fire_trigger_webhook_use_case`):
- **Аутентификация без новых секретов**: используется существующий principal
  `/api/v1` — отзываемый Bearer API-токен (`ApiTokenAuthMiddleware`) либо
  cookie-сессия с CSRF/Origin (`ApiCookieAuthMiddleware`), плюс общий
  `ApiRateLimitMiddleware` и `BodyLimitMiddleware`.
  - **Ограничение scope Bearer-токена**: действующие API-токены `/api/v1` пока
    не разделяются по scope и дают доступ ко всему `/api/v1` от имени владельца,
    а не только к webhook-эндпоинту. Внешним интеграциям следует выдавать
    отдельный отзываемый токен и отзывать его при компрометации до появления
    scoped-токенов.
- **Допуск только явно разрешённого триггера владельца**: чужой и отсутствующий
  `trigger_id` дают единый `404 not_found`; допускается только `kind=agent_prompt`
  с `payload.webhook_enabled=True` и `enabled=True` (иначе `422 invalid_command`).
- **Без произвольного промпта и переопределений**: тело запроса допускает
  только опциональный `event_id` (или пустое тело при заголовке
  `Idempotency-Key`); любые посторонние поля (`prompt`, `agent`, `model`,
  `user_id`, `conversation_id` и др.) отклоняются до вызова сценария.
  Диспетчеризация выполняется только через `TriggerDispatcher` по сохранённому
  шаблону владельца (`execution_class='scheduled'`, `user_role='user'`).
- **Атомарное резервирование, аренда и восстановление без миграций**:
  `reserve_webhook_run` в одной транзакции блокирует строку триггера
  (`SELECT ... FOR UPDATE`), проверяет допуск, существующее срабатывание по
  детерминированному `trigger_run_id` (`trun_wh_<sha256[:32]>`) и суточную
  квоту `max_runs_per_day` в `timezone` триггера.
  - Уже принятый `event_id` (`run_id IS NOT NULL` или терминальный статус,
    включая ранее принятый запуск, позднее завершившийся как `failed`/`cancelled`)
    проверяется до квоты и возвращает `200 OK` с `duplicate=True` и исходным
    `run_id` без повторного запуска и расхода квоты.
  - Незавершённая диспетчеризация (`started`, `run_id IS NULL`) удерживает
    аренду `dispatch_lease_seconds` (по умолчанию 30 с): параллельный повтор
    получает `409 operation_in_progress`; после истечения аренды (сбой/отмена
    процесса) повтор тем же `event_id` перехватывает аренду и передиспетчеризует
    с теми же `turn_key` (`trigger:<trigger_id>:webhook:<sha256[:32]>`),
    `stored.scheduled_for` и детерминированным `conversation_id`
    (`trigger-wh-<sha256[:32]>` для `conversation_mode='new'`).
  - Отложенное срабатывание (`deferred` при `BusyError`) и временный сбой
    приёма (`dispatch_failed`, `turn_accept_write_failed`,
    `run_execution_unavailable`) также передиспетчеризуются при повторе тем же
    `event_id` без дополнительного расхода суточной квоты и без увеличения
    серии ошибок `consecutive_failures` (повторы `503` одним событием не
    переводят триггер в авто-паузу).
  - Запись исхода `record_webhook_dispatch_result`, `record_dispatch_result` и
    `complete_run_sync` соблюдают единый порядок блокировок с
    `reserve_webhook_run` (`app.user_triggers ... FOR UPDATE` →
    `app.trigger_runs`), исключая ABBA-deadlock при конкурентных повторах.
    `record_webhook_dispatch_result` использует CAS по `expected_updated_at`
    (`status='started' AND run_id IS NULL`) и обновляет только `last_status`,
    `consecutive_failures` и `enabled` (авто-пауза на 5-й постоянной ошибке
    подряд), **не перезаписывая** `next_fire_at` и `last_fired_at`
    расписания/событийного debounce.
  - **Известные границы без смены схемы**: повтор `deferred` на следующие
    локальные сутки переиспользует исходный слот `scheduled_for` и не списывает
    новую квоту следующего дня; планировщик считает квоту без `FOR UPDATE` на
    `user_triggers` и при редкой одновременной гонке с webhook может превысить
    суточный лимит на 1; правка шаблона/агента триггера между повторами
    неподтверждённого события меняет `command_fingerprint` и даёт постоянный
    `422` (`idempotency_conflict`), даже если предыдущая попытка уже приняла
    запуск.
- **Квота и честные HTTP-статусы**:
  - `202 Accepted` (`ok=true, duplicate=false`) — запуск принят;
  - `200 OK` (`ok=true, duplicate=true`) — дубликат ранее принятого события;
  - `409 Conflict` (`busy` при `deferred`, `operation_in_progress` при
    параллельной обработке того же `event_id`) — безопасен повтор с тем же
    `event_id`;
  - `503 Service Unavailable` (`api_unavailable`) — временный сбой приёма или
    отключённый контур, допускает повтор с тем же `event_id`;
  - `422 Unprocessable Entity` (`invalid_command`) — неподдерживаемое поле,
    отсутствие opt-in, пауза или постоянный отказ диспетчера;
  - `429 Too Many Requests` (`too_many_attempts`) — исчерпана суточная квота
    (фиксируется не более одной детерминированной строки `skipped_budget`
    `trun_skip_<sha256(trigger_id:budget:local_date)[:32]>` и идемпотентное
    уведомление `trigger.budget_exhausted` в день) либо общий rate-limit `/api/v1`.
  - Активные запуски сверяются `TriggerScheduler._sync_runs`.

## Хранилище и lifecycle

- `app.user_triggers` — T1, PII `personal`, retention `account`, explicit
  удаление; `app.trigger_runs` — T2, PII `personal`, retention `180 days`,
  explicit удаление (старые строки удаляет `purge_terminal_runs`).
- Индексы: `(user_id, updated_at DESC, trigger_id DESC)` и частичный
  `(next_fire_at) WHERE enabled AND next_fire_at IS NOT NULL`; у срабатываний —
  `(user_id, created_at DESC)`, `status` и уникальный
  `(trigger_id, scheduled_for)`.
- Миграция `348_user_triggers` расширяет `runs_execution_class_check`
  значением `scheduled` и CHECK уведомлений платформенными видами `trigger.*`
  и артефактом `user_trigger` (без продуктовых видов источника).

## Тесты

- `tests/unit/domain/test_cron_schedule.py` — парсер, шаги/списки/диапазоны,
  ошибки, минимальный интервал, DST spring-forward/fall-back, interval.
- `tests/unit/application/test_user_triggers.py` — CRUD и ownership A/B,
  валидация, квота, все виды диспетчеризации, идемпотентность, авто-пауза
  после 5 ошибок, awaiting_decision и уведомления, событийные триггеры,
  входящие webhook-события (`FireTriggerWebhookUseCase`).
- `tests/unit/ui_reflex/api/test_write_webhooks.py` — HTTP-граница
  `POST /api/v1/webhooks/triggers/{trigger_id}`: Bearer и cookie/CSRF,
  per-user rate-limit, запрет произвольного промпта/переопределений, ownership
  A/B, пауза/квота и сквозное подавление дубликатов.
- `tests/unit/infrastructure/test_pg_notify.py` — HMAC-канал, размер сигнала,
  отсутствие PII, эмиссия внутри транзакции и только реального INSERT.
- `tests/integration/test_user_triggers.py` — PostgreSQL-адаптер (ownership,
  `SKIP LOCKED`, уникальность срабатывания); без `SISYPHUS_TEST_DATABASE_URL`
  модуль пропускается.
