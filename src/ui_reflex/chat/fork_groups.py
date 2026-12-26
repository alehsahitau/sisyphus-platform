"""Карточки ForkAdvisor / SpeculativeFork: проекция, загрузка и действия владельца.

UI остаётся тонким: чтение и решение выполняют прикладные сценарии, а состояние
хранит только JSON-примитивы карточек. Предложение ветвления не запускает run
само — «Ответвить» открывает обычный черновик ветки; спекулятивные ветки
read-only и становятся видимыми в истории только после явного adopt.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.errors import ApplicationError
from src.application.speculative_fork.dto import (
    AdoptSpeculativeBranchCommand,
    ResolveForkProposalCommand,
)
from src.infrastructure.logging import get_logger
from src.ui_reflex.chat import branch as chat_branch
from src.ui_reflex.chat.follow import BUSY_STATUSES
from src.ui_reflex.i18n import DEFAULT_LOCALE, format_short_datetime, plural, resolve, translate_error
from src.ui_reflex.projection.status import RUN_STATUS_KEYS, run_status_label as branch_status_label
from src.ui_reflex.workspace.navigation import conversation_route

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

__all__ = [
    'FORK_GROUPS_WATCH_INTERVAL_MS',
    'FORK_GROUPS_WATCH_MAX_ATTEMPTS',
    'MAX_VISIBLE_FORK_GROUPS',
    'ForkGroupRow',
    'ForkGroupsMixin',
    'branch_fields',
    'fork_group_row',
    'fork_group_rows',
    'load_fork_groups',
    'refresh_fork_groups',
    'reset_fork_groups',
    'stop_fork_groups_watch',
    'supports_fork_groups',
    'watch_fork_groups_after_terminal',
]

_log = get_logger(__name__)

#: Сколько последних видимых групп показывать в доке, чтобы не раздувать чат.
MAX_VISIBLE_FORK_GROUPS = 3
#: Интервал и предел ожидания post-terminal группы ForkAdvisor (5 × 3 с = 15 с).
FORK_GROUPS_WATCH_INTERVAL_MS = 3000
FORK_GROUPS_WATCH_MAX_ATTEMPTS = 5

#: JSON-примитивы строки группы: скаляры и вложенный список веток.
ForkGroupRow = dict[str, str | list[dict[str, str]]]

_VISIBLE_STATUSES: frozenset[str] = frozenset({'proposed', 'running', 'adjudicating', 'decided', 'tied', 'failed'})
_ACTIVE_STATUSES: frozenset[str] = frozenset({'running', 'adjudicating'})

_STATUS_LABEL_KEYS: dict[str, str] = {
    'proposed': 'chat.fork_group.status_proposed',
    'running': 'chat.fork_group.status_running',
    'adjudicating': 'chat.fork_group.status_adjudicating',
    'decided': 'chat.fork_group.status_decided',
    'tied': 'chat.fork_group.status_tied',
    'failed': 'chat.fork_group.status_failed',
}

_STATUS_TONES: dict[str, str] = {
    'proposed': 'neutral',
    'running': 'accent',
    'adjudicating': 'accent',
    'decided': 'success',
    'tied': 'warning',
    'failed': 'danger',
}

_TITLE_KEYS: dict[str, str] = {
    'proposed': 'chat.fork_group.proposal_title',
    'running': 'chat.fork_group.running_title',
    'adjudicating': 'chat.fork_group.adjudicating_title',
    'decided': 'chat.fork_group.decided_title',
    'tied': 'chat.fork_group.tied_title',
    'failed': 'chat.fork_group.failed_title',
}

_HINT_KEYS: dict[str, str] = {
    'proposed': 'chat.fork_group.proposal_hint',
    'running': 'chat.fork_group.running_hint',
    'adjudicating': 'chat.fork_group.adjudicating_hint',
    'decided': 'chat.fork_group.decided_hint',
    'tied': 'chat.fork_group.tied_hint',
    'failed': 'chat.fork_group.failed_hint',
}

_STRATEGY_KEYS: dict[str, str] = {
    'direct': 'chat.fork_group.branch_strategy_direct',
    'alternative': 'chat.fork_group.branch_strategy_alternative',
}
_UNKNOWN_STRATEGY_KEY = 'chat.fork_group.branch_strategy_unknown'


def _field(item: Any, name: str, default: Any = None) -> Any:
    """Прочитать поле DTO или словаря (совместимость с фейками тестов)."""
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _text(value: Any) -> str:
    """Строковое значение без потери пустого результата."""
    return '' if value is None else str(value)


def _enum_value(value: Any) -> str:
    """Значение StrEnum либо строки в нижнем регистре."""
    raw = getattr(value, 'value', value)
    return _text(raw).strip().lower()


def _truthy(value: Any) -> bool:
    """Признак из bool-поля DTO или строкового `'1'`/`'true'`."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {'1', 'true', 'yes'}
    return bool(value)


def _locale(state: Any) -> str:
    """Локаль состояния или локаль по умолчанию."""
    return str(getattr(state, 'locale', '') or DEFAULT_LOCALE)


def supports_fork_groups(state: Any) -> bool:
    """Показывает ли поверхность карточки ветвления (виджет поддержки — нет)."""
    method = getattr(state, 'supports_fork', None)
    if callable(method):
        try:
            return bool(method())
        except Exception:  # noqa: BLE001 - неизвестная поверхность не показывает карточки
            return False
    return bool(getattr(state, 'SUPPORTS_FORK', True))


def branch_fields(branch: Any, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Собрать JSON-примитивы ветки для карточки владельца."""
    strategy = _enum_value(_field(branch, 'strategy', ''))
    strategy_label = resolve(_STRATEGY_KEYS.get(strategy, _UNKNOWN_STRATEGY_KEY), locale)
    run_status = _enum_value(_field(branch, 'run_status', ''))
    status_label = branch_status_label(run_status, locale) if run_status in RUN_STATUS_KEYS else ''
    index_text = _text(_field(branch, 'branch_index', ''))
    return {
        'branch_id': _text(_field(branch, 'branch_id', '')),
        'branch_index': index_text,
        'strategy': strategy,
        'strategy_label': strategy_label,
        'conversation_id': _text(_field(branch, 'conversation_id', '')),
        'run_status': run_status,
        'run_status_label': status_label,
        'excerpt': _text(_field(branch, 'excerpt', '')).strip(),
        'adopted': '1' if _truthy(_field(branch, 'adopted', False)) else '0',
    }


def fork_group_row(view: Any, *, locale: str = DEFAULT_LOCALE) -> ForkGroupRow | None:
    """Собрать строку видимой группы; скрытые/принятые предложения дают `None`."""
    status = _enum_value(_field(view, 'status', ''))
    if status not in _VISIBLE_STATUSES:
        return None
    kind = _enum_value(_field(view, 'kind', ''))
    source_title = _text(_field(view, 'source_title', '')).strip()
    source_excerpt = _text(_field(view, 'source_excerpt', '')).strip()
    raw_branches = _field(view, 'branches', ()) or ()
    branches = [branch_fields(branch, locale=locale) for branch in raw_branches]
    winner_branch_id = _text(_field(view, 'winner_branch_id', ''))
    winner_branch = next((branch for branch in branches if branch['branch_id'] == winner_branch_id), None)
    winner_excerpt = winner_branch['excerpt'] if winner_branch is not None else ''
    created = _field(view, 'created_at', None)
    created_iso = ''
    created_label = ''
    if isinstance(created, datetime):
        created_iso = created.isoformat()
        created_label = format_short_datetime(created, locale)
    elif created is not None:
        created_iso = _text(created)
        created_label = created_iso
    return {
        'group_id': _text(_field(view, 'group_id', '')),
        'kind': kind,
        'status': status,
        'source_run_id': _text(_field(view, 'source_run_id', '')),
        'source_title': source_title,
        'source_excerpt': source_excerpt,
        'status_label': resolve(_STATUS_LABEL_KEYS[status], locale),
        'status_tone': _STATUS_TONES[status],
        'title': resolve(_TITLE_KEYS[status], locale),
        'hint': resolve(_HINT_KEYS[status], locale),
        'created_label': created_label,
        'created_at_iso': created_iso,
        'winner_branch_id': winner_branch_id,
        'winner_conversation_id': _text(_field(view, 'winner_conversation_id', '')),
        'winner_excerpt': winner_excerpt,
        'winner_adopted': winner_branch['adopted'] if winner_branch is not None else '0',
        'adjudication_reason': _text(_field(view, 'adjudication_reason', '')),
        'error_code': _text(_field(view, 'error_code', '')),
        'has_branches': '1' if branches else '0',
        'branches_label': plural(len(branches), 'chat.fork_group.branches', locale) if branches else '',
        'branches': branches,
    }


def fork_group_rows(views: Sequence[Any], *, locale: str = DEFAULT_LOCALE) -> list[ForkGroupRow]:
    """Спроецировать видимые группы в порядке backend, оставив последние три."""
    rows: list[ForkGroupRow] = []
    for view in views:
        row = fork_group_row(view, locale=locale)
        if row is None:
            continue
        rows.append(row)
        if len(rows) >= MAX_VISIBLE_FORK_GROUPS:
            break
    return rows


def _clear_fork_groups(state: Any, *, clear_busy: bool = True) -> None:
    """Очистить карточки и ожидание; busy снимается при смене разговора/principal."""
    state.fork_groups = []
    state.fork_groups_loaded = False
    state.fork_groups_watching = False
    state.fork_groups_watch_attempts = 0
    if clear_busy:
        state.fork_groups_busy_id = ''
        state.fork_groups_busy_branch_id = ''


def reset_fork_groups(state: Any) -> None:
    """Сбросить карточки, ожидание и busy-флаги при новом/загруженном разговоре."""
    _clear_fork_groups(state)


def stop_fork_groups_watch(state: Any) -> None:
    """Остановить ограниченное ожидание post-terminal группы (новый запуск/сброс)."""
    state.fork_groups_watching = False
    state.fork_groups_watch_attempts = 0


async def _read_groups(
    state: Any,
    container: Any,
    *,
    user_id: str,
) -> tuple[str, list[ForkGroupRow], bool]:
    """Прочитать группы владельца; ошибка даёт пустой список и WARNING без контента."""
    conversation_id = _text(getattr(state, '_conversation_id', ''))
    if not conversation_id or not user_id:
        return '', [], False
    query = getattr(container, 'list_fork_groups_query', None)
    if query is None:
        return conversation_id, [], False
    try:
        views = await query.execute(user_id=user_id, conversation_id=conversation_id)
    except ApplicationError as exc:
        _log.warning(
            'reflex: группы ветвления не прочитаны',
            extra={
                'user_id': user_id,
                'conversation_id': conversation_id,
                'code': exc.code,
                'error_type': type(exc).__name__,
            },
        )
        return conversation_id, [], False
    except Exception as exc:  # noqa: BLE001 - карточки не должны ломать чат
        _log.warning(
            'reflex: чтение групп ветвления сорвалось',
            extra={
                'user_id': user_id,
                'conversation_id': conversation_id,
                'error_type': type(exc).__name__,
            },
        )
        return conversation_id, [], False
    return conversation_id, fork_group_rows(views, locale=_locale(state)), True


async def load_fork_groups(state: Any, container: Any, user_id: str) -> None:
    """Загрузить группы текущего разговора (event/hydrate-контекст)."""
    if not supports_fork_groups(state):
        _clear_fork_groups(state)
        return
    conversation_id = _text(getattr(state, '_conversation_id', ''))
    if not conversation_id or not user_id:
        _clear_fork_groups(state)
        return
    loaded_conversation, rows, loaded = await _read_groups(state, container, user_id=user_id)
    if loaded_conversation != _text(getattr(state, '_conversation_id', '')):
        return
    state.fork_groups = rows
    state.fork_groups_loaded = loaded
    if rows or not loaded:
        stop_fork_groups_watch(state)


async def refresh_fork_groups(state: Any, container: Any, user_id: str) -> None:
    """Перечитать группы из фоновой задачи watcher/follower под блокировкой state."""
    if not supports_fork_groups(state):
        async with state:
            _clear_fork_groups(state, clear_busy=False)
        return
    requested_conversation = _text(getattr(state, '_conversation_id', ''))
    if not requested_conversation or not user_id:
        async with state:
            if _text(getattr(state, '_conversation_id', '')) == requested_conversation:
                _clear_fork_groups(state)
        return
    loaded_conversation, rows, loaded = await _read_groups(state, container, user_id=user_id)
    async with state:
        if _text(getattr(state, '_conversation_id', '')) != loaded_conversation:
            return
        state.fork_groups = rows
        state.fork_groups_loaded = loaded
        if rows:
            stop_fork_groups_watch(state)


async def watch_fork_groups_after_terminal(state: Any, container: Any, user_id: str) -> None:
    """Первый refresh после терминала и ограниченное ожидание post-terminal группы."""
    if not supports_fork_groups(state):
        async with state:
            _clear_fork_groups(state, clear_busy=False)
        return
    requested_conversation = _text(getattr(state, '_conversation_id', ''))
    if not requested_conversation or not user_id:
        async with state:
            if _text(getattr(state, '_conversation_id', '')) == requested_conversation:
                _clear_fork_groups(state)
        return
    loaded_conversation, rows, loaded = await _read_groups(state, container, user_id=user_id)
    query = getattr(container, 'list_fork_groups_query', None)
    advisor_enabled = bool(getattr(query, 'enabled', True))
    async with state:
        if _text(getattr(state, '_conversation_id', '')) != loaded_conversation:
            return
        state.fork_groups = rows
        state.fork_groups_loaded = loaded
        if rows or not advisor_enabled:
            stop_fork_groups_watch(state)
        elif loaded:
            state.fork_groups_watching = True
            state.fork_groups_watch_attempts = 0
        else:
            stop_fork_groups_watch(state)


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
    return str(user_id or '') or None


def _action_busy(state: Any) -> bool:
    """Идёт ли уже решение по карточке: повторный клик отсекается до await."""
    return bool(
        _text(getattr(state, 'fork_groups_busy_id', '')) or _text(getattr(state, 'fork_groups_busy_branch_id', ''))
    )


def _find_group(state: Any, group_id: str) -> Mapping[str, Any] | None:
    """Найти строку группы в локальной проекции."""
    for item in getattr(state, 'fork_groups', None) or []:
        if isinstance(item, Mapping) and _text(item.get('group_id')) == group_id:
            return item
    return None


def _find_branch(group: Mapping[str, Any], branch_id: str) -> Mapping[str, Any] | None:
    """Найти ветку внутри строки группы."""
    branches = group.get('branches')
    if not isinstance(branches, list):
        return None
    for branch in branches:
        if isinstance(branch, Mapping) and _text(branch.get('branch_id')) == branch_id:
            return branch
    return None


def _remove_group(state: Any, group_id: str) -> None:
    """Убрать группу из локальной проекции после решения."""
    state.fork_groups = [
        item for item in (getattr(state, 'fork_groups', None) or []) if _text(item.get('group_id')) != group_id
    ]


def _replace_group(state: Any, group_id: str, updated: ForkGroupRow) -> None:
    """Заменить строку группы обновлённой проекцией."""
    state.fork_groups = [updated if _text(item.get('group_id')) == group_id else item for item in state.fork_groups]


def _conversation_for_branch(result: Any, branch_id: str) -> str:
    """Разговор ветки из ответа adopt по её `branch_id`."""
    for branch in _field(result, 'branches', ()) or ():
        if _text(_field(branch, 'branch_id', '')) == branch_id:
            conversation_id = _text(_field(branch, 'conversation_id', ''))
            if conversation_id:
                return conversation_id
    return _text(_field(result, 'winner_conversation_id', ''))


def _handle_resolve_error(
    state: Any,
    *,
    user_id: str,
    group_id: str,
    locale: str,
    exc: ApplicationError,
) -> None:
    """Безопасный отказ решения по предложению без сырых серверных текстов."""
    reason = _text((exc.details or {}).get('reason'))
    if exc.code == 'not_found' or reason == 'fork_proposal_resolved':
        _remove_group(state, group_id)
        key = 'chat.notice.fork_group_unavailable' if exc.code == 'not_found' else 'chat.notice.fork_group_resolved'
        _notify(state, resolve(key, locale), 'info')
        _log.warning(
            'reflex: предложение ветвления недоступно для решения',
            extra={
                'user_id': user_id,
                'group_id': group_id,
                'code': exc.code,
                'reason': reason,
                'error_type': type(exc).__name__,
            },
        )
        return
    _log.warning(
        'reflex: решение по предложению ветвления отклонено',
        extra={
            'user_id': user_id,
            'group_id': group_id,
            'code': exc.code,
            'error_type': type(exc).__name__,
        },
    )
    _notify(state, translate_error(exc.code, locale, message=exc.message), 'error')


async def _resolve_proposal_action(  # noqa: C901, PLR0911 - линейные guard'ы действия
    state: Any, group_id: str, *, action: str
) -> AsyncIterator[Any]:
    """Принять или отклонить предложение с busy-кадром до await."""
    target = _text(group_id).strip()
    if not target or _action_busy(state) or not supports_fork_groups(state):
        return
    locale = _locale(state)
    user_id = await _principal(state)
    if user_id is None:
        _notify(state, resolve('chat.notice.auth_required', locale), 'error')
        return
    group = _find_group(state, target)
    if group is None:
        _notify(state, resolve('chat.notice.fork_group_unavailable', locale), 'info')
        return
    source_run_id = _text(group.get('source_run_id'))
    if action == 'accept':
        if str(getattr(state, 'status', '') or '') in BUSY_STATUSES:
            _notify(state, resolve('chat.notice.conversation_busy', locale), 'info')
            return
        if not source_run_id:
            _notify(state, resolve('chat.notice.fork_group_unavailable', locale), 'info')
            return
    state.fork_groups_busy_id = target
    try:
        yield
        await get_container().resolve_fork_proposal_use_case.execute(
            ResolveForkProposalCommand(user_id=user_id, group_id=target, action=action)
        )
    except ApplicationError as exc:
        _handle_resolve_error(state, user_id=user_id, group_id=target, locale=locale, exc=exc)
        return
    except Exception as exc:  # noqa: BLE001 - граница адаптера
        _log.error(
            'reflex: решение по предложению ветвления не выполнено',
            extra={
                'user_id': user_id,
                'group_id': target,
                'action': action,
                'error_type': type(exc).__name__,
            },
            exc_info=True,
        )
        _notify(state, resolve('chat.notice.fork_action_failed', locale), 'error')
        return
    finally:
        state.fork_groups_busy_id = ''
    _remove_group(state, target)
    if action == 'accept':
        event = await chat_branch.start_fork(state, source_run_id)
        _log.info(
            'reflex: предложение ветвления принято',
            extra={
                'user_id': user_id,
                'group_id': target,
                'draft_created': bool(getattr(state, 'has_fork_draft', False)),
            },
        )
        if event is not None:
            yield event
        return
    _log.info(
        'reflex: предложение ветвления отклонено',
        extra={'user_id': user_id, 'group_id': target},
    )
    _notify(state, resolve('chat.notice.fork_proposal_dismissed', locale), 'info')


async def _open_fork_branch(state: Any, group_id: str, branch_id: str) -> AsyncIterator[Any]:
    """Принять ветку через adopt и перейти в её разговор после busy-кадра."""
    target = _text(group_id).strip()
    branch_target = _text(branch_id).strip()
    if not target or not branch_target or _action_busy(state) or not supports_fork_groups(state):
        return
    locale = _locale(state)
    user_id = await _principal(state)
    if user_id is None:
        _notify(state, resolve('chat.notice.auth_required', locale), 'error')
        return
    group = _find_group(state, target)
    branch = _find_branch(group, branch_target) if group is not None else None
    if group is None or branch is None or _text(group.get('kind')) != 'speculative':
        _notify(state, resolve('chat.notice.fork_group_unavailable', locale), 'info')
        return
    fallback_conversation = _text(branch.get('conversation_id')) or _text(group.get('winner_conversation_id'))
    state.fork_groups_busy_id = target
    state.fork_groups_busy_branch_id = branch_target
    try:
        yield
        result = await get_container().adopt_speculative_branch_use_case.execute(
            AdoptSpeculativeBranchCommand(user_id=user_id, group_id=target, branch_id=branch_target)
        )
    except ApplicationError as exc:
        _log.warning(
            'reflex: ветка ветвления не открыта',
            extra={
                'user_id': user_id,
                'group_id': target,
                'branch_id': branch_target,
                'code': exc.code,
                'error_type': type(exc).__name__,
            },
        )
        if exc.code == 'not_found':
            _notify(state, resolve('chat.notice.fork_group_unavailable', locale), 'info')
        else:
            _notify(state, translate_error(exc.code, locale, message=exc.message), 'error')
        return
    except Exception as exc:  # noqa: BLE001 - граница адаптера
        _log.error(
            'reflex: ветка ветвления не открыта',
            extra={
                'user_id': user_id,
                'group_id': target,
                'branch_id': branch_target,
                'error_type': type(exc).__name__,
            },
            exc_info=True,
        )
        _notify(state, resolve('chat.notice.fork_action_failed', locale), 'error')
        return
    finally:
        state.fork_groups_busy_id = ''
        state.fork_groups_busy_branch_id = ''
    conversation_id = _conversation_for_branch(result, branch_target) or fallback_conversation
    if not conversation_id:
        _notify(state, resolve('chat.notice.fork_group_unavailable', locale), 'info')
        return
    updated = fork_group_row(result, locale=locale)
    if updated is not None and _text(updated.get('group_id')) == target:
        _replace_group(state, target, updated)
    _log.info(
        'reflex: ветка ветвления открыта',
        extra={
            'user_id': user_id,
            'group_id': target,
            'branch_id': branch_target,
            'conversation_id': conversation_id,
        },
    )
    _notify(state, resolve('chat.notice.fork_branch_opened', locale), 'info')
    yield rx.redirect(conversation_route(conversation_id), replace=True)


def _has_active_groups(state: Any) -> bool:
    """Есть ли группы, которые ещё готовятся или сравниваются."""
    for item in getattr(state, 'fork_groups', None) or []:
        if isinstance(item, Mapping) and _text(item.get('status')) in _ACTIVE_STATUSES:
            return True
    return False


async def _poll_fork_groups(state: Any) -> None:
    """Перечитать группы по видимому таймеру для активной группы или ожидания."""
    if not supports_fork_groups(state):
        return
    watching = bool(getattr(state, 'fork_groups_watching', False))
    if not watching and not _has_active_groups(state):
        return
    conversation_id = _text(getattr(state, '_conversation_id', ''))
    if not conversation_id:
        return
    user_id = await _principal(state)
    if user_id is None:
        return
    loaded_conversation, rows, loaded = await _read_groups(state, get_container(), user_id=user_id)
    if loaded_conversation != _text(getattr(state, '_conversation_id', '')):
        return
    state.fork_groups = rows
    state.fork_groups_loaded = loaded
    if rows:
        stop_fork_groups_watch(state)
        return
    if watching:
        attempts = int(getattr(state, 'fork_groups_watch_attempts', 0) or 0) + 1
        state.fork_groups_watch_attempts = attempts
        state.fork_groups_watching = attempts < FORK_GROUPS_WATCH_MAX_ATTEMPTS


def get_container() -> Any:
    """Вернуть контейнер приложения через ленивый импорт (тесты подменяют модуль)."""
    from src.bootstrap import get_app_container  # noqa: PLC0415 - разрыв цикла bootstrap ↔ ui_reflex

    return get_app_container()


class ForkGroupsMixin(rx.State, mixin=True):
    """Поля, computed vars и события карточек ForkAdvisor / SpeculativeFork."""

    #: Видимые группы текущего разговора (JSON-примитивы, не больше трёх).
    fork_groups: list[ForkGroupRow] = []  # noqa: RUF012 - class-level state Reflex
    #: Группа, по которой идёт решение/открытие ветки: кнопки не шлют второй клик.
    fork_groups_busy_id: str = ''
    fork_groups_busy_branch_id: str = ''
    #: Запрос групп завершён (в том числе пустым списком).
    fork_groups_loaded: bool = False
    #: Ограниченное ожидание post-terminal группы ForkAdvisor (5 опросов по 3 с).
    fork_groups_watching: bool = False
    fork_groups_watch_attempts: int = 0

    @rx.var
    def has_fork_groups(self) -> bool:
        """Есть ли карточки групп ветвления для показа."""
        return bool(self.fork_groups)

    @rx.var
    def has_active_fork_groups(self) -> bool:
        """Есть ли запущенные/сравниваемые группы для видимого опроса."""
        return any(
            isinstance(item, Mapping) and _text(item.get('status')) in _ACTIVE_STATUSES for item in self.fork_groups
        )

    @rx.var
    def fork_groups_polling(self) -> bool:
        """Нужно ли опрашивать статусы групп или ограниченно ждать post-terminal группу."""
        return self.has_active_fork_groups or self.fork_groups_watching

    @rx.var
    def shows_fork_groups_waiting(self) -> bool:
        """Показывать ли компактную строку ожидания: watching и карточек ещё нет."""
        return self.fork_groups_watching and not self.fork_groups

    @rx.var
    def shows_fork_groups_dock(self) -> bool:
        """Показывать ли общий док карточек: есть группы или идёт ограниченное ожидание."""
        return bool(self.fork_groups) or self.fork_groups_watching

    @rx.event
    async def poll_fork_groups(self) -> None:
        """Перечитать активные группы по скрытому видимому триггеру."""
        await _poll_fork_groups(self)

    @rx.event
    async def accept_fork_proposal(self, group_id: str) -> Any:
        """Принять предложение ветвления и открыть черновик ветки без запуска run."""
        async for event in _resolve_proposal_action(self, group_id, action='accept'):
            yield event

    @rx.event
    async def dismiss_fork_proposal(self, group_id: str) -> Any:
        """Отклонить предложение ветвления, ничего не запуская."""
        async for event in _resolve_proposal_action(self, group_id, action='dismiss'):
            yield event

    @rx.event
    async def open_fork_branch(self, group_id: str, branch_id: str) -> Any:
        """Принять выбранную спекулятивную ветку (adopt) и открыть её разговор."""
        async for event in _open_fork_branch(self, group_id, branch_id):
            yield event
