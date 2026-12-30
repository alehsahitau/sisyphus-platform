# `src/application/notifications` — уведомления владельца

> Слой `application`. Зависимости: `domain.notification`, `errors`, `shared`.
> Хранилище: `app.notifications`; UI — колокольчик в шапке. Контракт и критерии
> приёмки — [notifications](../plans/notifications.md).

## Зачем

Уведомление сообщает о значимом событии, которое произошло без участия
пользователя: цель подготовила результат, память обновлена куратором или
фоновая задача завершилась. Это **транспорт**, а не источник истины: запись
ссылается на артефакт парой `(artifact_type, artifact_id)` и не содержит ни
текста артефакта, ни пользовательских данных.

## Модель

`Notification`: `notification_id`, `user_id`, `kind`, `artifact_type`,
`artifact_id`, `created_at`, `read_at`.

Закрытый набор видов: `goal.ready`, `memory.updated`, `trigger.awaiting_decision`,
`trigger.paused_failures`, `trigger.budget_exhausted`, `skill.proposal_ready`,
`skill.auto_applied`, `subagent_task_ready`. Тип артефакта выводится из вида
сервером (`artifact_for`), поэтому клиент не может связать событие с чужим
объектом: `memory.updated` ведёт к `memory_revision` (`artifact_id` — строковый
`revision_id`), виды `trigger.*` — к `user_trigger` (`artifact_id` —
`trigger_id`), виды `skill.*` — к `skill_proposal` (`artifact_id` —
`proposal_id`), `subagent_task_ready` — к `subagent_task` (`artifact_id` —
`task_id`). Уведомление не содержит текста файлов памяти, полей скилла,
инструкций задачи или rationale и не создаётся для `no_changes`, ошибок,
конфликтов, паузы и удалённого аккаунта.

## Сценарии и запросы

- `NotificationService.publish(user_id, kind, artifact_id, notification_id=None)` —
  создать событие; при выключенном флаге ничего не пишет и возвращает `None`;
  триггеры передают детерминированный `notification_id` (`trigger-awaiting-<run>`,
  `trigger-paused-<trigger>-<run>`, `trigger-budget-<trigger>-<local_date>`),
  поэтому повтор не создаёт дубль. Для `skill.proposal_ready` и
  `skill.auto_applied` id детерминированы как `skill-proposal-<proposal_id>` и
  `skill-auto-applied-<proposal_id>`; для `subagent_task_ready` —
  `subagent-task-ready-<task_id>-<generation>` (fallback
  `subagent-task-ready-<artifact_id>`); сбой публикации после commit
  фиксируется `ERROR` и не откатывает предложение, применение или задачу.
- `NotificationService.mark_read` / `mark_all_read` — идемпотентные отметки;
  чужой идентификатор не отмечается и не подтверждает существование записи.
- `ListNotificationsQuery` — страница от новых к старым с курсором
  `(created_at, notification_id)`.
- `CountUnreadNotificationsQuery` — счётчик непрочитанного.

Владелец всегда приходит из проверенного principal; `user_id` из клиента или
модели не принимается.

## Флаг

`NotificationsConfig` (`NOTIFICATIONS_`, по умолчанию `false`). Пока флаг
выключен: события не пишутся, список пуст, счётчик нулевой, колокольчик не
рендерится. Выключение не требует миграции и не удаляет уже созданные записи.
Флаг попадает в снимок `RuntimeStatus.notifications_enabled`, поэтому UI не
читает конфиг напрямую.

## Хранилище и жизненный цикл

`app.notifications` — tier `T3`, PII `personal`, retention `30 days`, deletion
`explicit`, source `transport`. Адаптер — `PostgresNotificationRepository`
(общий пул `psycopg`, схема `app` явно). Индексы: `(user_id, created_at DESC,
notification_id DESC)` для списка и частичный `(user_id) WHERE read_at IS NULL`
для счётчика; миграция `320_memory_curator` добавляет значения
`memory.updated`/`memory_revision` в CHECK-ограничения и partial unique index
`(user_id, kind, artifact_type, artifact_id) WHERE kind='memory.updated'` для
идемпотентного повтора. Публикация `memory.updated` использует детерминированный
`notification_id='memory-revision-<revision_id>'` и выполняется после commit
активации; сбой уведомления логируется `ERROR` и не откатывает ревизию.
Миграция `349_skill_curator` добавляет виды `skill.proposal_ready`/
`skill.auto_applied` и артефакт `skill_proposal` в те же CHECK-ограничения;
миграция `348_user_triggers` добавляет виды `trigger.*` и артефакт
`user_trigger`; миграция `357_subagent_tasks` добавляет вид
`subagent_task_ready` и артефакт `subagent_task` в те же CHECK-ограничения.
Очистка — `maintenance.purge_expired_notifications` (30 дней,
advisory-lock 72401/15), при отсутствии `pg_cron` вызывается вручную.

## Границы

- Уведомление не дублирует содержимое артефакта и не заменяет историю чата.
- События уведомлений не пишутся в `app.run_events`: это отдельный транспорт.
- Производители на текущем срезе: `goal.ready` — `application/goals/notifier.py`
  (готовность цели); `memory.updated` — `application/memory_workspace/curation.py`
  (после commit активации ревизии); `skill.proposal_ready`/`skill.auto_applied`
  — `application/skill_curator/curation.py`; `trigger.awaiting_decision`,
  `trigger.paused_failures`, `trigger.budget_exhausted` —
  `application/triggers/scheduler.py`; `subagent_task_ready` —
  `application/subagent_tasks/wake.py` (идемпотентно после commit для
  доставляемого терминального исхода, когда автоматическое продолжение
  невозможно). Виды `watch.*` зарезервированы: подписок и циклов ещё нет,
  producer их не публикует.
- Удаление аккаунта и retention работают через `user_id`; связь с конкретным
  артефактом задаётся парой `(artifact_type, artifact_id)`.
- Каскада «удаление артефакта удаляет уведомление» нет: у `213_notifications`
  нет FK на `app.goals` или ревизии памяти. Запись удаляется отдельной записью
  `account_data_registry` при удалении аккаунта и по retention
  `purge_expired_notifications` (30 дней). Требование UX-NOTIF-010 остаётся
  открытым.

## UI

`notifications_popover()` в `src/ui_reflex/workspace/components/notifications.py`
встроен в `_header()`. Панель — немодальный `rx.popover` с обычным списком
ссылок; состояния «загрузка», «ошибка», «всё прочитано», «никогда не было» и
«артефакт недоступен» различаются. Загрузка — `NotificationsState` и
`workspace/sections/notifications.py` (`load_notifications`); `WorkspaceState`
делегирует `_load_notifications_state`. Переход закрывает панель, отмечает
запись прочитанной и ставит фокус на `#workspace-main`. Счётчик обновляется
скрытым триггером `data-visible-poll="notifications"` с
`data-poll-interval="60000"` (60 с) через `assets/visible-poll.js`:
`setInterval` живёт только на видимой вкладке, снимается при `document.hidden`,
а при возврате вкладки (`visibilitychange`) опрос выполняется сразу. Экран
«Цели» использует тот же механизм с интервалом 10 с. Тексты — каталог
`notifications.*` в обоих языках, дата — общий `timestamp`. Таймаута запроса 5 с
в коде нет: сбой запроса переводит счётчик и список в состояние ошибки.

Маршруты перехода (`workspace/sections/notifications.py::_artifact_path`):
`goal` → `/goals`, `memory_revision` → `/memory?tab=history&revision=<id>`,
`skill_proposal` → `/memory?tab=skills&proposal=<id>`, `subagent_task` →
`/chat?task=<task_id>` (карточка открывается owner-scoped запросом
`GetSubagentTaskQuery`). Для `user_trigger` отдельного раздела и маршрута пока
нет — `path` пустой. Ширина панели задана
локальной константой, а не токеном темы — тема общая для нескольких срезов и
меняется отдельно. E2e-приёмки нет; PII подтверждён unit-лог-тестом и DTO без
контента, событий/e2e нет; UX-NOTIF-010 не реализовано.

## Тесты

- `tests/unit/application/test_notifications.py` — инварианты вида, флаг,
  владение, идемпотентность, курсор, границы страницы, лог без текста
  артефакта;
- `tests/unit/ui_reflex/test_notifications_state.py` — состояния панели,
  прочтение, «прочитать все», устаревшая запись, JSON-примитивы state;
- `tests/unit/ui_reflex/test_assets_performance.py` — контракт
  `visible-poll.js` и скрытых триггеров уведомлений/целей;
- `tests/integration/test_postgres_notifications.py` — порядок, курсор,
  прочтение, изоляция владельцев на живом PostgreSQL;
- `tests/integration/test_postgres_acl_matrix.py` — A/B и аноним для
  уведомлений и целей;
- `tests/integration/test_postgres_account_data.py` — удаление аккаунта
  очищает `app.notifications` отдельной записью реестра;
- `tests/contract/test_db_catalog.py` — каталог, retention и путь удаления;
- `tests/unit/ui_reflex/` — каталог i18n, JSON-примитивы state, палитра.
