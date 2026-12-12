"""Read-модель памяти workspace: список, паузы и объяснение пустоты."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol
from uuid import UUID

from src.application.memory.dto import (
    MEMORY_LIST_DEFAULT_LIMIT,
    ConfirmMemoryCommand,
    DeleteMemoryCommand,
    ForgetAllMemoryCommand,
    ListMemoriesQuery,
    ProposeProcedureCommand,
    RejectMemoryCommand,
    ReviseMemoryCommand,
    SetMemoryControlsCommand,
    SetPinnedCommand,
)
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve
from src.ui_reflex.projection import memory_view
from src.ui_reflex.workspace.sections.errors import memory_error
from src.ui_reflex.workspace.sections.notices import settle_load_notice

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.bootstrap import AppContainer

__all__ = [
    'MemoryStateView',
    'confirm',
    'create_procedure',
    'delete',
    'forget_all',
    'load_memories',
    'reject',
    'revise',
    'set_controls',
    'toggle_pin',
]

_log = get_logger(__name__)


class MemoryStateView(Protocol):
    """Поля раздела памяти, которые обновляют загрузки и мутации."""

    memories: list[dict[str, str]]
    memory_read_paused: bool
    memory_write_paused: bool
    memory_notice: str
    memory_notice_kind: str
    memory_read_enabled: bool
    memory_show_history: bool
    locale: str


def _locale(view: MemoryStateView) -> str:
    """Язык представления; фейк без поля получает RU-фолбэк."""
    return str(getattr(view, 'locale', DEFAULT_LOCALE))


def _notify(view: MemoryStateView, text: str, kind: str = 'info') -> None:
    """Записать сообщение и его тон одной операцией: иначе цвет отстаёт от текста."""
    view.memory_notice = text
    view.memory_notice_kind = kind


async def load_memories(
    view: MemoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    keep_notice: bool = False,
) -> None:
    """Прочитать память владельца; список доступен и при выключенном чтении.

    Паузы чтения/записи приходят отдельным снимком состояния пользователя и не
    зависят от того, включён ли слой памяти в конфиге. `keep_notice` —
    перечитывание по следам действия: его сообщение остаётся на экране.
    """
    locale = _locale(view)
    try:
        items = await container.memory_service.list_memories(
            ListMemoriesQuery(
                user_id=user_id,
                include_history=view.memory_show_history,
                limit=MEMORY_LIST_DEFAULT_LIMIT,
            )
        )
        state = await container.memory_service.user_state(user_id)
    except Exception as exc:  # noqa: BLE001 - память не должна ломать workspace
        _log.warning(
            'workspace: память не прочитана',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
        _notify(view, resolve('workspace.memory.notice_load_failed', locale), 'error')
        view.memories = []
        return
    view.memories = [memory_view(item, locale=locale) for item in items]
    view.memory_read_paused = state.read_paused
    view.memory_write_paused = state.write_paused
    if not view.memory_read_enabled:
        explanation = resolve('workspace.memory.notice_disabled', locale)
    elif len(items) >= MEMORY_LIST_DEFAULT_LIMIT:
        explanation = resolve('workspace.memory.notice_limit', locale, count=MEMORY_LIST_DEFAULT_LIMIT)
    else:
        # Пустота — состояние списка, а не событие: её показывает пустая карточка
        # раздела, поэтому notice остаётся только для отказов и лимита.
        explanation = ''
    settle_load_notice(
        lambda text: _notify(view, text),
        explanation=explanation,
        keep_notice=keep_notice,
        current_notice=view.memory_notice,
    )


def _memory_id(raw: str) -> UUID:
    """Разобрать UUID из UI; невалидный id не должен ронять state."""
    try:
        return UUID(raw)
    except ValueError as exc:
        raise ValueError('Некорректный идентификатор памяти.') from exc


async def _apply(
    view: MemoryStateView,
    mutate: Callable[[], Awaitable[object]],
    *,
    success: str | None,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Выполнить мутацию, показать исход и перечитать список."""
    try:
        await mutate()
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'error_type': type(exc).__name__},
            exc_info=True,
        )
        _notify(view, memory_error(exc, _locale(view)), 'error')
    else:
        if success is None:
            # Действие без собственного сообщения: прошлый исход к нему не относится.
            _notify(view, '')
        else:
            _notify(view, success, 'success')
    await reload()


async def set_controls(
    view: MemoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    read_paused: bool | None,
    write_paused: bool | None,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Сохранить пользовательские переключатели памяти."""
    try:
        state = await container.memory_service.set_controls(
            SetMemoryControlsCommand(
                user_id=user_id,
                read_paused=view.memory_read_paused if read_paused is None else read_paused,
                write_paused=view.memory_write_paused if write_paused is None else write_paused,
            )
        )
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        _notify(view, memory_error(exc, _locale(view)), 'error')
    else:
        view.memory_read_paused = state.read_paused
        view.memory_write_paused = state.write_paused
        _notify(view, resolve('workspace.memory.notice_controls_saved', _locale(view)), 'success')
    await reload()


async def confirm(
    view: MemoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    memory_id: str,
    revision: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Подтвердить кандидата памяти."""
    await _apply(
        view,
        lambda: container.memory_service.confirm(
            ConfirmMemoryCommand(
                user_id=user_id,
                memory_id=_memory_id(memory_id),
                expected_revision=int(revision or 0),
            )
        ),
        success=resolve('workspace.memory.notice_confirmed', _locale(view)),
        reload=reload,
    )


async def reject(
    view: MemoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    memory_id: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Отклонить кандидата памяти."""
    await _apply(
        view,
        lambda: container.memory_service.reject(RejectMemoryCommand(user_id=user_id, memory_id=_memory_id(memory_id))),
        success=resolve('workspace.memory.notice_rejected', _locale(view)),
        reload=reload,
    )


async def toggle_pin(
    view: MemoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    memory_id: str,
    pinned: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Закрепить или открепить подтверждённую запись."""
    await _apply(
        view,
        lambda: container.memory_service.set_pinned(
            SetPinnedCommand(
                user_id=user_id,
                memory_id=_memory_id(memory_id),
                pinned=pinned != '1',
            )
        ),
        success=None,
        reload=reload,
    )


async def delete(
    view: MemoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    memory_id: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Удалить запись памяти (мягко, с зачисткой содержимого)."""
    await _apply(
        view,
        lambda: container.memory_service.delete(DeleteMemoryCommand(user_id=user_id, memory_id=_memory_id(memory_id))),
        success=resolve('workspace.memory.notice_deleted', _locale(view)),
        reload=reload,
    )


async def forget_all(
    view: MemoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    form_data: dict[str, str] | None,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Полностью забыть память после явного подтверждения."""
    if str((form_data or {}).get('confirm') or '').strip() != 'УДАЛИТЬ':
        _notify(view, resolve('workspace.memory.notice_clear_required', _locale(view)), 'error')
        return
    try:
        await container.memory_service.forget_all(ForgetAllMemoryCommand(user_id=user_id))
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        _notify(view, memory_error(exc, _locale(view)), 'error')
    else:
        _notify(view, resolve('workspace.memory.notice_cleared', _locale(view)), 'success')
        _log.info('workspace: память пользователя очищена', extra={'user_id': user_id})
    await reload()


async def create_procedure(
    view: MemoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    form_data: dict[str, str] | None,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Создать procedural-правило как кандидата."""
    content = str((form_data or {}).get('content') or '').strip()
    if not content:
        _notify(view, resolve('workspace.memory.notice_rule_required', _locale(view)), 'error')
        return
    await _apply(
        view,
        lambda: container.memory_service.propose_procedure(ProposeProcedureCommand(user_id=user_id, content=content)),
        success=resolve('workspace.memory.notice_rule_created', _locale(view)),
        reload=reload,
    )


async def revise(
    view: MemoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    form_data: dict[str, str] | None,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Исправить значение записи и подтвердить новую ревизию."""
    data = form_data or {}
    memory_id = str(data.get('memory_id') or '')
    value = str(data.get('value') or '').strip()
    slot_key = str(data.get('slot_key') or '')
    if not memory_id or not value:
        _notify(view, resolve('workspace.memory.notice_value_required', _locale(view)), 'error')
        return
    await _apply(
        view,
        lambda: container.memory_service.revise(
            ReviseMemoryCommand(
                user_id=user_id,
                memory_id=_memory_id(memory_id),
                expected_revision=int(data.get('revision') or 0),
                raw_value=value if slot_key else None,
                content=None if slot_key else value,
            )
        ),
        success=resolve('workspace.memory.notice_revised', _locale(view)),
        reload=reload,
    )
