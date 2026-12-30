"""Совместимое локальное раскрытие и ленивая загрузка полного следа запуска.

`ActivityUiState` оставлен для совместимости старого локального раскрытия:
группы шагов стартуют свёрнутыми и не читают эту настройку. `ActivityTraceMixin`
добавляет ограниченное состояние полного следа: пользователь раскрывает
скрытые строки группы по кнопке, а журнал архивного запуска читается через
`GetRunSnapshotQuery` с проверкой владельца владельцем сессии.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.errors import ApplicationError
from src.application.shared.query_limits import MAX_EVENT_PAGE
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n import DEFAULT_LOCALE, resolve
from src.ui_reflex.projection import run_activity_view

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_log = get_logger(__name__)

__all__ = [
    'ACTIVITY_FULL_MAX_PAGES',
    'ACTIVITY_FULL_ROW_LIMIT',
    'ActivityTraceMixin',
    'ActivityUiState',
    'activity_expanded_by_default',
    'toggle_activity_trace',
]

#: Предел строк полного следа в публичном состоянии: остальное не выгружается.
ACTIVITY_FULL_ROW_LIMIT = 200

#: Предел страниц журнала при раскрытии архивного запуска.
ACTIVITY_FULL_MAX_PAGES = 10


def _activity_expanded_default() -> bool:
    """Вернуть совместимое значение настройки старого локального раскрытия.

    Лента групп его не использует: группы всегда стартуют свёрнутыми. Сбой
    конфигурации не должен ломать совместимое состояние.
    """
    try:
        from src.infrastructure.config.reflex import ReflexSettings  # noqa: PLC0415 - конфиг нужен только здесь

        return bool(ReflexSettings.load().activity.expanded_by_default)
    except Exception as exc:  # noqa: BLE001 - UI не должен падать из-за настройки
        _log.warning(
            'reflex: настройка блока действий не прочитана',
            extra={'error_type': type(exc).__name__},
        )
        return False


def activity_expanded_by_default() -> bool:
    """Совместимое значение настройки; группы шагов его не читают."""
    return _activity_expanded_default()


class ActivityUiState(rx.State):
    """Совместимое локальное раскрытие: лента групп его не использует."""

    expanded: bool = False

    @rx.event
    def toggle(self) -> None:
        """Раскрыть или свернуть список действий."""
        self.expanded = not self.expanded

    @rx.event
    def collapse(self) -> None:
        """Вернуть блок к настроенному состоянию при смене запуска."""
        self.expanded = _activity_expanded_default()

    @rx.event
    def apply_default(self) -> None:
        """Применить настройку при открытии страницы."""
        self.expanded = _activity_expanded_default()


def get_container() -> Any:
    """Вернуть контейнер приложения через ленивый импорт."""
    from src.bootstrap import get_app_container  # noqa: PLC0415 - разрыв цикла bootstrap ↔ ui_reflex

    return get_app_container()


def _text(value: Any) -> str:
    """Строковое значение поля без `None`."""
    return str(value or '')


def _locale(state: Any) -> str:
    """Локаль состояния или локаль по умолчанию."""
    return _text(getattr(state, 'locale', '')) or DEFAULT_LOCALE


def _notify(state: Any, text: str, kind: str) -> None:
    """Показать notice через метод состояния; вне полного состояния — no-op."""
    notify = getattr(state, '_notify', None)
    if callable(notify):
        notify(text, kind)


async def _principal(state: Any) -> str | None:
    """Подтверждённый principal через метод состояния."""
    method = getattr(state, '_principal', None)
    if not callable(method):
        return None
    user_id = await method()
    return _text(user_id) or None


def _limited_notice(locale: str, total: int) -> str:
    """Честное ограничение полного следа: сколько строк всего и сколько показано."""
    return resolve(
        'chat.activity.full_limited',
        locale,
        limit=ACTIVITY_FULL_ROW_LIMIT,
        total=total,
    )


def _current_activity_rows(state: Any, run_id: str) -> list[dict[str, Any]] | None:
    """Полные строки текущего запуска из backend-переменных состояния."""
    raw = getattr(state, '_activity_rows', None) or []
    rows: list[dict[str, Any]] = [dict(row) for row in raw if isinstance(row, dict)]
    if not rows:
        return None
    current_run = _text(rows[0].get('run_id')) or _text(getattr(state, '_run_id', ''))
    return rows if current_run == run_id else None


async def _load_activity_events(run_id: str, user_id: str) -> tuple[list[Any], bool]:
    """Дочитать журнал запуска постранично; второй результат — упор в предел страниц."""
    query = getattr(get_container(), 'get_run_snapshot_query', None)
    if query is None:
        return [], False
    events: list[Any] = []
    cursor = -1
    for _ in range(ACTIVITY_FULL_MAX_PAGES):
        page = await query.execute(
            run_id=run_id,
            actor_user_id=user_id,
            after_seq=cursor,
            limit=MAX_EVENT_PAGE,
        )
        events.extend(page.events)
        if not page.events or page.next_seq <= cursor:
            return events, False
        cursor = page.next_seq
        if cursor >= page.run.last_seq:
            return events, False
    return events, True


class ActivityTraceMixin(rx.State, mixin=True):
    """Ограниченное состояние раскрытого полного следа одной группы шагов."""

    #: Запуск, для которого раскрыт полный след (`''` — не раскрыт).
    activity_full_for: str = ''
    #: Строки раскрытого следа: не больше `ACTIVITY_FULL_ROW_LIMIT`.
    activity_full_rows: list[dict[str, Any]] = []  # noqa: RUF012 - class-level state Reflex
    activity_full_loading: bool = False
    activity_full_loaded: bool = False
    activity_full_has_rows: bool = False
    #: Локализованная ошибка, ограничение или недоступность журнала.
    activity_full_notice: str = ''

    def clear_activity_trace(self) -> None:
        """Свернуть полный след и очистить его строки."""
        self.activity_full_for = ''
        self.activity_full_rows = []
        self.activity_full_loading = False
        self.activity_full_loaded = False
        self.activity_full_has_rows = False
        self.activity_full_notice = ''

    def sync_activity_trace(self, view: Any) -> None:
        """Обновить раскрытый текущий запуск, пока в него приходят новые шаги."""
        target = self.activity_full_for
        if not target or self.activity_full_loading:
            return
        rows: list[dict[str, Any]] = [dict(row) for row in getattr(view, '_activity_rows', []) if isinstance(row, dict)]
        if not rows:
            return
        current_run = _text(rows[0].get('run_id')) or _text(getattr(view, 'run_id', ''))
        if current_run != target:
            return
        limited = len(rows) > ACTIVITY_FULL_ROW_LIMIT
        stored = rows[-ACTIVITY_FULL_ROW_LIMIT:]
        notice = _limited_notice(_locale(self), len(rows)) if limited else ''
        if (
            stored == self.activity_full_rows
            and notice == self.activity_full_notice
            and self.activity_full_loaded
            and self.activity_full_has_rows
        ):
            return
        self.activity_full_rows = stored
        self.activity_full_notice = notice
        self.activity_full_loaded = True
        self.activity_full_has_rows = bool(stored)


async def _load_trace_rows(
    state: Any,
    target: str,
    user_id: str,
    locale: str,
) -> tuple[list[dict[str, Any]], str, bool]:
    """Прочитать строки полного следа: текущий запуск или журнал архивного."""
    try:
        current = _current_activity_rows(state, target)
        if current is not None:
            total = len(current)
            rows = current[-ACTIVITY_FULL_ROW_LIMIT:]
            notice = _limited_notice(locale, total) if total > ACTIVITY_FULL_ROW_LIMIT else ''
            return rows, notice, True
        events, journal_truncated = await _load_activity_events(target, user_id)
        all_rows = run_activity_view(events, locale=locale, logger=_log, all_rows=True)
        rows = [dict(row) for row in all_rows[-ACTIVITY_FULL_ROW_LIMIT:]]
        if not rows:
            notice = resolve('workspace.run_activity.unavailable', locale)
        elif journal_truncated:
            notice = resolve('chat.activity.full_partial', locale)
        elif len(all_rows) > ACTIVITY_FULL_ROW_LIMIT:
            notice = _limited_notice(locale, len(all_rows))
        else:
            notice = ''
        return rows, notice, True
    except ApplicationError as exc:
        _log.warning(
            'reflex: полный след запуска не прочитан',
            extra={'run_id': target, 'code': exc.code, 'error_type': type(exc).__name__},
        )
        return [], resolve('workspace.run_activity.load_failed', locale), False
    except Exception as exc:  # noqa: BLE001 - граница UI не должна падать из-за журнала
        _log.error(
            'reflex: полный след запуска не прочитан',
            extra={'run_id': target, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        return [], resolve('workspace.run_activity.load_failed', locale), False


async def toggle_activity_trace(state: Any, run_id: str) -> AsyncIterator[Any]:
    """Раскрыть или свернуть полный след группы шагов.

    Текущий запуск берётся из backend-строк без сетевого раундтрипа; архивный
    или восстановленный читается из журнала с ACL по `actor_user_id`.
    """
    target = _text(run_id).strip()
    if not target:
        return
    same_target = _text(state.activity_full_for) == target
    if same_target and state.activity_full_loading:
        return
    if same_target and (state.activity_full_loaded or state.activity_full_has_rows):
        state.clear_activity_trace()
        return

    locale = _locale(state)
    state.clear_activity_trace()
    user_id = await _principal(state)
    if user_id is None:
        _notify(state, resolve('chat.notice.auth_required', locale), 'error')
        return

    state.activity_full_for = target
    state.activity_full_loading = True
    yield None

    rows, notice, loaded = await _load_trace_rows(state, target, user_id, locale)
    if _text(state.activity_full_for) == target:
        state.activity_full_rows = rows
        state.activity_full_loading = False
        state.activity_full_loaded = loaded
        state.activity_full_has_rows = bool(rows)
        state.activity_full_notice = notice
