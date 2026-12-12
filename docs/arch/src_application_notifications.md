# `src/application/notifications` — уведомления владельца

> Слой `application`. Зависимости: `domain.notification`, `errors`, `shared`.
> Хранилище: `app.notifications`; UI — колокольчик в шапке. Контракт и критерии
> приёмки — [notifications](../plans/notifications.md).

## Зачем

Уведомление сообщает о значимом событии, которое произошло без участия
пользователя: цель подготовила результат, подписка нашла изменения, доступ или
бюджет закончился. Это **транспорт**, а не источник истины: запись ссылается на
артефакт парой `(artifact_type, artifact_id)` и не содержит текстов материалов
ни пользовательских данных.

## Модель

`Notification`: `notification_id`, `user_id`, `kind`, `artifact_type`,
`artifact_id`, `created_at`, `read_at`.

Закрытый набор видов: `goal.ready`, `watch.delta`, `watch.grant_missing`,
`watch.budget_exhausted`. Тип артефакта выводится из вида сервером
(`artifact_for`), поэтому клиент не может связать событие с чужим объектом.

## Сценарии и запросы

- `NotificationService.publish(user_id, kind, artifact_id)` — создать событие;
  при выключенном флаге ничего не пишет и возвращает `None`.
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
для счётчика. Очистка — `maintenance.purge_expired_notifications` (30 дней,
advisory-lock 72401/15), при отсутствии `pg_cron` вызывается вручную.

## Границы

- Уведомление не дублирует содержимое артефакта и не заменяет историю чата.
- События уровня подписки не идут в `app.run_events`: история подписки читается
  из её собственных таблиц.
- Производитель `goal.ready` приходит из среза цели; `watch.*` появятся вместе
  с подписками.
- Каскад «удаление артефакта удаляет уведомление» появится вместе с таблицами
  целей и подписок и их внешними ключами; сейчас удаление аккаунта и retention
  работают через `user_id`.

## UI

`notifications_popover()` в `src/ui_reflex/workspace/components/notifications.py`
встроен в `_header()`. Панель — немодальный `rx.popover` с обычным списком
ссылок; состояния «загрузка», «ошибка», «всё прочитано», «никогда не было» и
«артефакт недоступен» различаются. Загрузка — `WorkspaceState._load_notifications`
через прикладные запросы; переход закрывает панель, отмечает запись прочитанной
и ставит фокус на `#workspace-main`; счётчик обновляется таймером `rx.moment`
раз в 60 секунд без перечитывания списка. Тексты — каталог `notifications.*` в
обоих языках, дата — общий `timestamp`.

Ограничения среза: `visibilitychange` не подписан (остаётся таймер); переход к
цели и циклу ведёт на зарезервированные экраны, потому что сами экраны ещё не
реализованы; ширина панели задана локальной константой, а не токеном темы —
тема общая для нескольких срезов и меняется отдельно.

## Тесты

- `tests/unit/application/test_notifications.py` — инварианты вида, флаг,
  владение, идемпотентность, курсор, границы страницы;
- `tests/integration/test_postgres_notifications.py` — порядок, курсор,
  прочтение, изоляция владельцев на живом PostgreSQL;
- `tests/contract/test_db_catalog.py` — каталог, retention и путь удаления;
- `tests/unit/ui_reflex/` — каталог i18n, JSON-примитивы state, палитра.
