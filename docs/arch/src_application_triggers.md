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
  `prompt_template`, опциональные `attached_skill_slugs` и `conversation_mode`
  (`dedicated`/`new`); `research_digest` — `title` и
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
  после 5 ошибок, awaiting_decision и уведомления, событийные триггеры.
- `tests/unit/infrastructure/test_pg_notify.py` — HMAC-канал, размер сигнала,
  отсутствие PII, эмиссия внутри транзакции и только реального INSERT.
- `tests/integration/test_user_triggers.py` — PostgreSQL-адаптер (ownership,
  `SKIP LOCKED`, уникальность срабатывания); без `SISYPHUS_TEST_DATABASE_URL`
  модуль пропускается.
