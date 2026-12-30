"""Загрузка и действия уведомлений для `WorkspaceState`.

Раздел не знает о репозиториях: список и счётчик приходят прикладными
запросами, прочтение — сервисом уведомлений. Ошибка запроса не блокирует шапку:
состояние различает «загрузка», «ошибка», «нет записей» и «всё прочитано».
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from src.application.notifications.dto import NotificationCursor
from src.ui_reflex.i18n import format_short_datetime, plural, resolve
from src.ui_reflex.workspace.navigation import memory_route, section_route

if TYPE_CHECKING:
    from src.bootstrap import AppContainer

__all__ = ['load_notifications', 'mark_all_read', 'open_notification', 'refresh_counter']

_log = logging.getLogger(__name__)

#: Размер страницы колокольчика: совпадает с `NotificationsConfig.page_size` по смыслу.
PAGE_SIZE = 20


def _kind_key(kind: str) -> str:
    """Ключ каталога для вида уведомления: `goal.ready` → `...kind.goal_ready`."""
    return f'notifications.kind.{kind.replace(".", "_")}'


def _artifact_path(artifact_type: str, artifact_id: str) -> str:
    """Маршрут артефакта по типу; цель и память живут на разделах реестра."""
    if artifact_type == 'goal':
        return section_route('goals')
    if artifact_type == 'memory_revision':
        return memory_route(tab='history', revision=str(artifact_id or ''))
    if artifact_type == 'skill_proposal':
        return memory_route(tab='skills', proposal=str(artifact_id or ''))
    if artifact_type == 'subagent_task':
        target = str(artifact_id or '').strip()
        return f'{section_route("chat")}?task={quote(target, safe="")}' if target else ''
    return ''


def _view(item: Any, locale: str) -> dict[str, str]:
    """Собрать JSON-примитивы для UI: без доменного объекта в state."""
    path = _artifact_path(item.artifact_type.value, str(item.artifact_id or ''))
    return {
        'notification_id': item.notification_id,
        'kind_label': resolve(_kind_key(item.kind.value), locale),
        'created_label': format_short_datetime(item.created_at, locale),
        'created_iso': item.created_at.isoformat(),
        'path': path,
        'is_read': 'true' if item.is_read else 'false',
    }


def _aria(locale: str, unread: int) -> tuple[int, str, str]:
    """Счётчик, подпись и доступное имя кнопки для известного числа."""
    label = plural(unread, 'notifications.unread', locale) if unread else ''
    title = resolve('notifications.title', locale)
    return unread, label, f'{title}: {label}' if label else title


def _cursor(state: Any) -> NotificationCursor | None:
    """Восстановить курсор из state; пустое или битое значение — начало списка."""
    if not state.notifications_cursor_at or not state.notifications_cursor_id:
        return None
    try:
        created_at = datetime.fromisoformat(state.notifications_cursor_at)
    except ValueError:
        _log.debug('workspace: курсор уведомлений сброшен', extra={'reason': 'invalid_cursor'})
        return None
    return NotificationCursor(created_at=created_at, notification_id=state.notifications_cursor_id)


async def load_notifications(
    state: Any,
    container: AppContainer,
    *,
    user_id: str,
    append: bool = False,
) -> None:
    """Прочитать страницу уведомлений и счётчик непрочитанного."""
    if not state.notifications_enabled:
        state.notifications = []
        state.notifications_unread = 0
        state.notifications_has_more = False
        return
    state.notifications_loading = not append
    state.notifications_error = False
    state.notifications_missing = False
    try:
        page = await container.list_notifications_query.execute(
            user_id=user_id,
            limit=PAGE_SIZE,
            cursor=_cursor(state) if append else None,
        )
        unread = await container.count_unread_notifications_query.execute(user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - ошибка шапки не должна ломать раздел
        _log.warning('workspace: уведомления не прочитаны', extra={'error_type': type(exc).__name__})
        state.notifications_loading = False
        state.notifications_error = True
        # Устаревшее число рядом с ошибкой врёт: счётчик и список очищаются.
        state.notifications = []
        state.notifications_unread = 0
        state.notifications_label = ''
        state.notifications_aria = resolve('notifications.error', state.locale)
        state.notifications_has_more = False
        return
    items = [_view(item, state.locale) for item in page.items]
    state.notifications = [*state.notifications, *items] if append else items
    state.notifications_unread, state.notifications_label, state.notifications_aria = _aria(state.locale, unread)
    if page.next_cursor is not None:
        state.notifications_cursor_at = page.next_cursor.created_at.isoformat()
        state.notifications_cursor_id = page.next_cursor.notification_id
        state.notifications_has_more = True
    else:
        state.notifications_cursor_at = ''
        state.notifications_cursor_id = ''
        state.notifications_has_more = False
    state.notifications_loading = False


async def refresh_counter(state: Any, container: AppContainer, *, user_id: str) -> None:
    """Обновить только счётчик и имя кнопки, не трогая загруженный список."""
    if not state.notifications_enabled or state.notifications_error:
        return
    try:
        unread = await container.count_unread_notifications_query.execute(user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - тихий опрос не должен ломать шапку
        _log.debug('workspace: счётчик уведомлений не обновлён', extra={'error_type': type(exc).__name__})
        return
    state.notifications_unread, state.notifications_label, state.notifications_aria = _aria(state.locale, unread)


async def open_notification(state: Any, container: AppContainer, *, user_id: str, notification_id: str) -> str:
    """Отметить уведомление прочитанным и вернуть путь артефакта.

    Путь берётся из уже загруженного списка владельца, поэтому чужой
    идентификатор ничего не открывает: его просто нет в state.
    """
    item = next((entry for entry in state.notifications if entry['notification_id'] == notification_id), None)
    if item is None:
        state.notifications_missing = True
        return ''
    try:
        await container.notification_service.mark_read(user_id=user_id, notification_id=notification_id)
    except Exception as exc:  # noqa: BLE001 - переход важнее отметки, причина остаётся в логе
        # Локально не отмечаем: после reload запись снова стала бы непрочитанной.
        _log.warning('workspace: уведомление не отмечено', extra={'error_type': type(exc).__name__})
    else:
        item['is_read'] = 'true'
    unread = await container.count_unread_notifications_query.execute(user_id=user_id)
    state.notifications_unread, state.notifications_label, state.notifications_aria = _aria(state.locale, unread)
    path = str(item.get('path') or '')
    if not path:
        state.notifications_missing = True
    return path


async def mark_all_read(state: Any, container: AppContainer, *, user_id: str) -> None:
    """Отметить все уведомления прочитанными и обновить видимое состояние."""
    try:
        await container.notification_service.mark_all_read(user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - повтор доступен кнопкой, шапка не ломается
        _log.warning('workspace: уведомления не отмечены', extra={'error_type': type(exc).__name__})
        state.notifications_action_error = True
        return
    state.notifications_action_error = False
    for item in state.notifications:
        item['is_read'] = 'true'
    state.notifications_unread, state.notifications_label, state.notifications_aria = _aria(state.locale, 0)
