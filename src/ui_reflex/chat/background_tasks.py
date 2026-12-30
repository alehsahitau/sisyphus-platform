"""Фоновые задачи саб-агентов в основном чате: строки, загрузка и действия.

Состояние хранит только JSON-примитивы; чтение и отмена идут через
owner-scoped запросы и сценарии контейнера. Карточки строятся из БД и
переживают reload, а результат подгружается лениво при раскрытии.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.errors import ApplicationError
from src.application.subagent_tasks import CancelSubagentTaskCommand, SubagentCancelSource
from src.application.subagent_tasks.common import BACKGROUND_TASKS_WINDOW, background_tasks_revision
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n import DEFAULT_LOCALE, resolve, translate_error
from src.ui_reflex.projection import background_task_row, background_tasks_key

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.bootstrap import AppContainer

__all__ = [
    'BACKGROUND_TASKS_LIMIT',
    'BackgroundTasksMixin',
    'cancel_background_task',
    'fetch_background_task_rows',
    'load_background_tasks',
    'load_focused_background_task',
    'merge_background_task_rows',
    'open_background_task_result',
    'set_background_task_result_loading',
]

_log = get_logger(__name__)

#: Столько последних задач разговора показывается в доке.
BACKGROUND_TASKS_LIMIT = BACKGROUND_TASKS_WINDOW

_RESULT_FIELDS = (
    'result_loaded',
    'result_loading',
    'result_open',
    'result_error',
    'result_text',
    'result_caveat',
    'files',
)


def _locale(state: Any) -> str:
    """Локаль состояния либо локаль по умолчанию."""
    return str(getattr(state, 'locale', '') or DEFAULT_LOCALE)


def _notice(state: Any, text: str, kind: str = 'info') -> None:
    """Показать сообщение в чате, если состояние поддерживает notice."""
    notifier = getattr(state, '_notify', None)
    if callable(notifier):
        notifier(text, kind)


def _preserve_result_fields(old: Mapping[str, Any] | None, fresh: dict[str, Any]) -> dict[str, Any]:
    """Сохранить раскрытый результат, если задача и поколение не изменились."""
    if old is None:
        return fresh
    same_generation = str(old.get('generation') or '') == str(fresh.get('generation') or '')
    same_finish = str(old.get('finished_at_iso') or '') == str(fresh.get('finished_at_iso') or '')
    if not (same_generation and same_finish):
        return fresh
    for name in _RESULT_FIELDS:
        if name in old:
            fresh[name] = old[name]
    return fresh


def merge_background_task_rows(
    existing: Sequence[Mapping[str, Any]],
    fresh: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Слить свежие строки с уже раскрытыми результатами по `task_id`."""
    old_by_id = {str(row.get('task_id') or ''): row for row in existing}
    merged: list[dict[str, Any]] = []
    for item in fresh:
        row = dict(item)
        merged.append(_preserve_result_fields(old_by_id.get(str(row.get('task_id') or '')), row))
    return merged


def _summary_key_from_views(views: Sequence[Any]) -> str:
    """Ключ набора задач в том же формате, что отдаёт композитное состояние."""
    items = list(views)
    active = sum(
        1
        for item in items
        if str(getattr(getattr(item, 'status', None), 'value', getattr(item, 'status', '')) or '') == 'active'
    )
    undelivered = sum(1 for item in items if bool(getattr(item, 'result_undelivered', False)))
    stamps = [
        item.updated_at.astimezone(UTC) if item.updated_at.tzinfo is not None else item.updated_at.replace(tzinfo=UTC)
        for item in items
        if isinstance(getattr(item, 'updated_at', None), datetime)
    ]
    revision = background_tasks_revision(
        count=len(items),
        active=active,
        undelivered=undelivered,
        updated_at=max(stamps) if stamps else None,
    )
    return background_tasks_key(active, undelivered, revision)


async def _fetch_background_task_rows(
    container: AppContainer,
    *,
    user_id: str,
    conversation_id: str,
    locale: str = DEFAULT_LOCALE,
    existing: Sequence[Mapping[str, Any]] = (),
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Прочитать строки карточек и вычислить ключ набора для watcher'а."""
    query = getattr(container, 'list_subagent_tasks_query', None)
    if query is None:
        return [dict(row) for row in existing], None
    moment = now or datetime.now(tz=UTC)
    views = await query.execute(
        user_id=user_id,
        parent_conversation_id=conversation_id,
        limit=BACKGROUND_TASKS_LIMIT,
    )
    fresh = [background_task_row(view, locale=locale, now=moment) for view in views]
    return merge_background_task_rows(existing, fresh), _summary_key_from_views(views)


async def fetch_background_task_rows(
    container: AppContainer,
    *,
    user_id: str,
    conversation_id: str,
    locale: str = DEFAULT_LOCALE,
    existing: Sequence[Mapping[str, Any]] = (),
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Прочитать задачи разговора владельца и собрать строки карточек."""
    rows, _summary_key = await _fetch_background_task_rows(
        container,
        user_id=user_id,
        conversation_id=conversation_id,
        locale=locale,
        existing=existing,
        now=now,
    )
    return rows


async def load_background_tasks(
    state: Any,
    container: AppContainer,
    *,
    user_id: str,
    conversation_id: str,
    summary_key: str | None = None,
    quiet: bool = False,
    lock: bool = False,
) -> bool:
    """Перечитать карточки задач разговора; `False`, если чтение не удалось."""
    if not conversation_id:
        return False
    locale = _locale(state)
    existing = [dict(row) for row in getattr(state, 'background_tasks', ()) or ()]
    try:
        rows, derived_key = await _fetch_background_task_rows(
            container,
            user_id=user_id,
            conversation_id=conversation_id,
            locale=locale,
            existing=existing,
        )
    except Exception as exc:  # noqa: BLE001 - карточки не должны ломать чат
        _log.warning(
            'reflex: фоновые задачи разговора не прочитаны',
            extra={
                'user_id': user_id,
                'conversation_id': conversation_id,
                'code': getattr(exc, 'code', ''),
                'error_type': type(exc).__name__,
            },
        )
        if quiet:
            return False
        if lock:
            async with state:
                state.background_tasks_error = True
        else:
            state.background_tasks_error = True
        return False
    effective_key = summary_key if summary_key is not None else derived_key
    if lock:
        async with state:
            if str(getattr(state, '_conversation_id', '') or '') != conversation_id:
                return False
            state.background_tasks = rows
            state.background_tasks_error = False
            if effective_key is not None:
                state._background_tasks_key = effective_key
    else:
        state.background_tasks = rows
        state.background_tasks_error = False
        if effective_key is not None:
            state._background_tasks_key = effective_key
    return True


async def load_focused_background_task(
    state: Any,
    container: AppContainer,
    *,
    user_id: str,
    task_id: str,
) -> bool:
    """Открыть карточку задачи по `task_id` из ссылки уведомления."""
    target = str(task_id or '').strip()
    if not target:
        return False
    query = getattr(container, 'get_subagent_task_query', None)
    state.background_task_focus_id = target
    if query is None:
        state.background_tasks = []
        state.background_tasks_error = True
        return False
    try:
        view = await query.execute(user_id=user_id, task_id=target)
    except ApplicationError as exc:
        _log.warning(
            'reflex: фоновая задача по ссылке не найдена',
            extra={'user_id': user_id, 'task_id': target, 'code': exc.code},
        )
        state.background_tasks = []
        state.background_tasks_error = False
        _notice(state, translate_error(exc.code, _locale(state), message=exc.message), 'error')
        return False
    except Exception as exc:  # noqa: BLE001 - ссылка не должна ронять чат
        _log.warning(
            'reflex: фоновая задача по ссылке не прочитана',
            extra={'user_id': user_id, 'task_id': target, 'error_type': type(exc).__name__},
        )
        state.background_tasks = []
        state.background_tasks_error = True
        return False
    state.background_tasks = [background_task_row(view, locale=_locale(state))]
    state.background_tasks_error = False
    return True


def _replace_row(state: Any, task_id: str, update: Mapping[str, Any]) -> bool:
    """Заменить одну строку списка, сохранив порядок; вернуть признак находки."""
    replaced = False
    rows: list[dict[str, Any]] = []
    for row in getattr(state, 'background_tasks', ()) or ():
        current = dict(row)
        if str(current.get('task_id') or '') == task_id:
            current.update(update)
            replaced = True
        rows.append(current)
    if replaced:
        state.background_tasks = rows
    return replaced


def set_background_task_result_loading(state: Any, task_id: str, *, loading: bool) -> None:
    """Пометить строку как загружающую результат (перед первым await)."""
    update: dict[str, Any] = {'result_loading': '1' if loading else '0'}
    if loading:
        update['result_error'] = ''
    _replace_row(state, task_id, update)


async def cancel_background_task(
    state: Any,
    container: AppContainer,
    *,
    user_id: str,
    task_id: str,
    conversation_id: str = '',
) -> bool:
    """Отменить задачу владельца через сценарий и обновить её карточку."""
    target = str(task_id or '').strip()
    if not target:
        return False
    cancel = getattr(container, 'cancel_subagent_task_use_case', None)
    locale = _locale(state)
    if cancel is None:
        _notice(state, resolve('chat.background_tasks.cancel_failed', locale), 'error')
        return False
    try:
        result = await cancel.execute(
            CancelSubagentTaskCommand(
                actor_user_id=user_id,
                task_id=target,
                source=SubagentCancelSource.USER,
                parent_conversation_id=str(conversation_id or '').strip(),
            )
        )
    except ApplicationError as exc:
        _log.warning(
            'reflex: фоновая задача не отменена',
            extra={'user_id': user_id, 'task_id': target, 'code': exc.code},
        )
        _notice(state, translate_error(exc.code, locale, message=exc.message), 'error')
        return False
    except Exception as exc:  # noqa: BLE001 - граница адаптера
        _log.warning(
            'reflex: фоновая задача не отменена',
            extra={'user_id': user_id, 'task_id': target, 'error_type': type(exc).__name__},
        )
        _notice(state, resolve('chat.background_tasks.cancel_failed', locale), 'error')
        return False
    old = next(
        (row for row in getattr(state, 'background_tasks', ()) or () if str(row.get('task_id') or '') == target),
        None,
    )
    fresh = background_task_row(result.task, locale=locale)
    _replace_row(state, target, _preserve_result_fields(old, fresh))
    if result.cancelling:
        _notice(state, resolve('chat.background_tasks.cancel_requested', locale), 'info')
    else:
        _notice(state, resolve('chat.background_tasks.cancelled', locale), 'success')
    if conversation_id:
        await load_background_tasks(
            state,
            container,
            user_id=user_id,
            conversation_id=conversation_id,
            quiet=True,
        )
    return True


async def open_background_task_result(  # noqa: C901, PLR0911 - линейный протокол раскрытия
    state: Any,
    container: AppContainer,
    *,
    user_id: str,
    task_id: str,
) -> bool:
    """Раскрыть/свернуть результат задачи; текст читается owner-scoped запросом."""
    target = str(task_id or '').strip()
    if not target:
        return False
    rows = list(getattr(state, 'background_tasks', ()) or ())
    row = next((item for item in rows if str(item.get('task_id') or '') == target), None)
    if row is None:
        return False
    if str(row.get('result_loaded') or '') == '1':
        _replace_row(state, target, {'result_open': '0' if str(row.get('result_open') or '') == '1' else '1'})
        return True
    query = getattr(container, 'get_subagent_task_query', None)
    locale = _locale(state)
    if query is None:
        _replace_row(
            state,
            target,
            {'result_loading': '0', 'result_error': resolve('chat.background_tasks.result_error', locale)},
        )
        return False
    generation = str(row.get('generation') or '')
    try:
        view = await query.execute(user_id=user_id, task_id=target)
    except ApplicationError as exc:
        _log.warning(
            'reflex: результат фоновой задачи не прочитан',
            extra={'user_id': user_id, 'task_id': target, 'code': exc.code},
        )
        update = {
            'result_loading': '0',
            'result_error': translate_error(exc.code, locale, message=exc.message),
        }
    except Exception as exc:  # noqa: BLE001 - карточка не должна ломать чат
        _log.warning(
            'reflex: результат фоновой задачи не прочитан',
            extra={'user_id': user_id, 'task_id': target, 'error_type': type(exc).__name__},
        )
        update = {
            'result_loading': '0',
            'result_error': resolve('chat.background_tasks.result_error', locale),
        }
    else:
        fresh = background_task_row(view, locale=locale)
        update = {
            'result_loaded': '1',
            'result_loading': '0',
            'result_open': '1',
            'result_error': '',
            'result_text': str(getattr(view, 'result_excerpt', '') or ''),
            'result_caveat': str(getattr(view, 'caveat', '') or ''),
            'files': fresh.get('files', []),
        }
        if not update['result_text'] and not update['files']:
            update['result_error'] = resolve('chat.background_tasks.result_empty', locale)
    current = next(
        (item for item in getattr(state, 'background_tasks', ()) or () if str(item.get('task_id') or '') == target),
        None,
    )
    if current is None:
        return False
    if generation and str(current.get('generation') or '') not in {'', generation}:
        return False
    _replace_row(state, target, update)
    return 'result_error' not in update or not update['result_error']


def _active_container() -> Any:
    """Контейнер через точку подмены адаптера чата (без цикла импортов)."""
    from src.ui_reflex.chat import conversation  # noqa: PLC0415 - разрыв цикла conversation -> background_tasks

    return conversation.get_app_container()


class BackgroundTasksMixin(rx.State, mixin=True):
    """Поля, computed vars и события карточек фоновых задач в чате."""

    if TYPE_CHECKING:
        _conversation_id: str
        locale: str

        async def _principal(self) -> str | None: ...

        def _notify(self, text: str, kind: str = 'info') -> None: ...

    #: Карточки фоновых задач разговора: только JSON-примитивы из проекции.
    background_tasks: list[dict[str, Any]] = []  # noqa: RUF012 - class-level state Reflex
    background_tasks_error: bool = False
    background_task_focus_id: str = ''
    background_task_action_id: str = ''
    #: Ключ набора задач из композитного состояния: watcher не перечитывает
    #: карточки, пока он не изменился.
    _background_tasks_key: str = ''

    @rx.var
    def has_background_tasks(self) -> bool:
        """Есть ли фоновые задачи для карточек над композером."""
        return bool(self.background_tasks)

    @rx.var
    def background_tasks_polling(self) -> bool:
        """Нужно ли опрашивать состояние: есть активные или недоставленные задачи."""
        return any(
            str(row.get('status') or '') in {'pending', 'running', 'cancelling'}
            or str(row.get('result_undelivered') or '') == 'true'
            for row in self.background_tasks
        )

    @rx.event
    async def cancel_background_task(self, task_id: str) -> Any:
        """Отменить фоновую задачу владельца через прикладной сценарий."""
        if self.background_task_action_id:
            return
        target = str(task_id or '').strip()
        if not target:
            return
        user_id = await self._principal()
        if user_id is None:
            self._notify(resolve('chat.notice.auth_required', self.locale), 'error')
            return
        self.background_task_action_id = target
        try:
            yield
            await cancel_background_task(
                self,
                _active_container(),
                user_id=user_id,
                task_id=target,
                conversation_id=self._conversation_id,
            )
        finally:
            self.background_task_action_id = ''

    @rx.event
    async def toggle_background_task_result(self, task_id: str) -> Any:
        """Раскрыть результат завершённой задачи или свернуть его."""
        if self.background_task_action_id:
            return
        target = str(task_id or '').strip()
        if not target:
            return
        row = next(
            (item for item in self.background_tasks if str(item.get('task_id') or '') == target),
            None,
        )
        if row is None:
            return
        user_id = await self._principal()
        if user_id is None:
            self._notify(resolve('chat.notice.auth_required', self.locale), 'error')
            return
        if str(row.get('result_loaded') or '') == '1':
            await open_background_task_result(self, _active_container(), user_id=user_id, task_id=target)
            return
        self.background_task_action_id = target
        set_background_task_result_loading(self, target, loading=True)
        await self._reload_background_task_ui()
        try:
            yield
            await open_background_task_result(self, _active_container(), user_id=user_id, task_id=target)
        finally:
            self.background_task_action_id = ''
            set_background_task_result_loading(self, target, loading=False)

    @rx.event
    async def refresh_background_tasks(self) -> None:
        """Перечитать карточки фоновых задач вручную."""
        user_id = await self._principal()
        if user_id is None:
            return
        container = _active_container()
        if self._conversation_id:
            await load_background_tasks(
                self,
                container,
                user_id=user_id,
                conversation_id=self._conversation_id,
            )
            return
        if self.background_task_focus_id:
            await load_focused_background_task(
                self,
                container,
                user_id=user_id,
                task_id=self.background_task_focus_id,
            )

    async def _reload_background_task_ui(self) -> None:
        """Опубликовать смену флага загрузки результата в Reflex-состоянии."""
        self.background_tasks = [dict(row) for row in self.background_tasks]

    async def _reload_background_tasks(self, container: Any, *, user_id: str, summary_key: str = '') -> bool:
        """Перечитать карточки из watcher'а только при смене набора задач."""
        if not self._conversation_id:
            return True
        return await load_background_tasks(
            self,
            container,
            user_id=user_id,
            conversation_id=self._conversation_id,
            summary_key=summary_key,
            quiet=True,
            lock=True,
        )

    def reset_background_tasks(self) -> None:
        """Очистить карточки фоновых задач при смене разговора/пользователя."""
        self.background_tasks = []
        self.background_tasks_error = False
        self.background_task_focus_id = ''
        self.background_task_action_id = ''
        self._background_tasks_key = ''
