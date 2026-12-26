"""Предложения куратора скиллов и ручной анализ диалогов в разделе памяти.

Все проверки владельца и ревизий выполняет прикладной фасад; слой UI хранит
только JSON-примитивы, показывает честные disabled/empty/error состояния и
передаёт в правку исключительно поля формы `UserSkillFields`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from src.application.errors import NotFoundError, VersionConflictError
from src.application.user_skills.dto import UserSkillFields
from src.ui_reflex.i18n import format_short_datetime, resolve
from src.ui_reflex.projection import (
    iso_moment_value,
    skill_proposal_detail_view,
    skill_proposal_diff_rows,
    skill_proposal_row,
)
from src.ui_reflex.workspace.derivations import normalize_skill_proposal_filter
from src.ui_reflex.workspace.sections._common import locale_of, set_section_notice
from src.ui_reflex.workspace.sections.errors import skill_curation_error, skill_proposal_error
from src.ui_reflex.workspace.sections.memory_skills import _clear_skill_form, load_skills
from src.ui_reflex.workspace.sections.memory_view import MemoryStateView, _facade

if TYPE_CHECKING:
    from src.bootstrap import AppContainer

__all__ = [
    'SKILL_CURATION_FAST_POLLS',
    'SKILL_CURATION_MAX_POLLS',
    'SKILL_CURATION_MAX_POLL_ERRORS',
    'apply_skill_curator_overview',
    'approve_skill_proposal',
    'close_proposal_edit',
    'load_skill_curator_overview',
    'load_skill_proposals',
    'open_proposal_edit',
    'poll_skill_curation',
    'reject_skill_proposal',
    'request_skill_curation',
    'reset_skill_curator_content',
    'reset_skill_curator_state',
    'rollback_skill_proposal',
    'save_proposal_edit',
    'select_skill_proposal',
    'set_skill_proposal_filter',
    'skill_curator_status_key',
    'skill_curator_status_label',
    'skill_curator_status_tone',
]

_log = logging.getLogger(__name__)

_ACTIVE_STATUSES = frozenset({'pending', 'running'})
_TERMINAL_STATUSES = frozenset({'completed', 'no_changes', 'discarded', 'failed'})
_SKILL_PROPOSAL_LIMIT = 50

#: Число быстрых опросов куратора скиллов после запуска, затем интервал растёт.
SKILL_CURATION_FAST_POLLS = 20
#: Предел опросов: дальше UI честно перестаёт опрашивать и просит обновить позже.
SKILL_CURATION_MAX_POLLS = 300
#: Предел подряд идущих отказов запроса статуса.
SKILL_CURATION_MAX_POLL_ERRORS = 5


def _clear_proposal_selection(view: MemoryStateView) -> None:
    """Убрать выбранное предложение, diff и незавершённую правку формы."""
    if view.memory_skill_proposal_editing:
        _clear_skill_form(view)
    view.memory_skill_proposal_id = ''
    view.memory_skill_proposal_detail = {}
    view.memory_skill_proposal_diff = []
    view.memory_skill_proposal_editing = False


def reset_skill_curator_state(view: MemoryStateView) -> None:
    """Честно сбросить состояние куратора, когда слой выключен или недоступен."""
    view.memory_skill_curator_enabled = False
    view.memory_skill_automode_enabled = False
    view.memory_skill_curator_paused = False
    view.memory_skill_last_curated_at = ''
    view.memory_skill_last_curated_at_iso = ''
    view.memory_skill_proposals = []
    view.memory_skill_proposals_loaded = False
    view.memory_skill_proposals_loading = False
    view.memory_skill_curation_polling = False
    view.memory_skill_curation_status = ''
    view.memory_skill_curation_job_id = ''
    view.memory_skill_curation_error_code = ''
    _clear_proposal_selection(view)


def reset_skill_curator_content(view: MemoryStateView) -> None:
    """Полностью очистить состояние куратора скиллов при смене/утрате principal."""
    reset_skill_curator_state(view)
    view.memory_skill_curator_schedule_days = 0
    view.memory_skill_proposal_filter = 'all'
    view.memory_skill_curation_requesting = False
    view.memory_skill_curation_polls = 0
    view.memory_skill_curation_poll_errors = 0
    view.memory_skill_proposals_busy_id = ''
    view.memory_skill_proposal_loading = False
    view.memory_skill_proposal_saving = False


_SKILL_CURATOR_STATUS_KEYS: dict[str, str] = {
    'active': 'workspace.memory.skill_curator_active_badge',
    'paused': 'workspace.memory.skill_curator_paused_badge',
    'disabled': 'workspace.memory.skill_curator_disabled_title',
}

_SKILL_CURATOR_STATUS_TONES: dict[str, str] = {
    'active': 'success',
    'paused': 'warning',
    'disabled': 'neutral',
}


def skill_curator_status_key(view: MemoryStateView) -> str:
    """Машинный ключ состояния куратора скиллов для `data-*` и подписи."""
    if not view.memory_skill_curator_enabled:
        return 'disabled'
    return 'paused' if view.memory_skill_curator_paused else 'active'


def skill_curator_status_label(view: MemoryStateView, locale: str) -> str:
    """Локализованная подпись состояния куратора скиллов."""
    key = _SKILL_CURATOR_STATUS_KEYS[skill_curator_status_key(view)]
    return resolve(key, locale)


def skill_curator_status_tone(view: MemoryStateView) -> str:
    """Тон бейджа куратора скиллов без опоры только на цвет."""
    return _SKILL_CURATOR_STATUS_TONES[skill_curator_status_key(view)]


def apply_skill_curator_overview(view: MemoryStateView, overview: Any, *, locale: str) -> None:
    """Записать флаги и настройки куратора скиллов в JSON-поля состояния."""
    enabled = bool(getattr(overview, 'skill_curator_enabled', False))
    view.memory_skill_curator_enabled = enabled
    view.memory_skill_automode_enabled = bool(getattr(overview, 'skill_automode_enabled', False))
    view.memory_skill_curator_paused = bool(getattr(overview, 'skill_curator_paused', False))
    view.memory_skill_curator_schedule_days = int(getattr(overview, 'skill_curator_schedule_days', 0) or 0)
    curated = getattr(overview, 'last_curated_at', None)
    view.memory_skill_last_curated_at = format_short_datetime(curated, locale) if curated is not None else ''
    view.memory_skill_last_curated_at_iso = iso_moment_value(curated)
    if not enabled:
        view.memory_skill_proposals = []
        view.memory_skill_proposals_loaded = False
        view.memory_skill_curation_polling = False
        view.memory_skill_curation_status = ''
        view.memory_skill_curation_job_id = ''
        view.memory_skill_curation_error_code = ''
        _clear_proposal_selection(view)


def _apply_curation_status(
    view: MemoryStateView,
    result: Any,
    *,
    clear_when_empty: bool = False,
) -> str:
    """Записать статус задачи куратора скиллов; вернуть фактический статус."""
    status = str(getattr(result, 'status', '') or '')
    job_id = str(getattr(result, 'job_id', '') or '')
    error_code = str(getattr(result, 'error_code', '') or '')
    if status or clear_when_empty:
        view.memory_skill_curation_status = status
        view.memory_skill_curation_job_id = job_id
        view.memory_skill_curation_error_code = error_code
    elif job_id:
        view.memory_skill_curation_job_id = job_id
    if status in _ACTIVE_STATUSES:
        view.memory_skill_curation_polling = True
        view.memory_skill_curation_poll_errors = 0
    elif status in _TERMINAL_STATUSES or clear_when_empty or not status:
        view.memory_skill_curation_polling = False
    return status


async def load_skill_curator_overview(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
) -> None:
    """Прочитать флаги/настройки куратора скиллов и статус его задачи."""
    if not view.memory_enabled:
        return
    locale = locale_of(view)
    facade = _facade(container)
    try:
        overview = await facade.skill_curator_overview(user_id)
    except Exception as exc:  # noqa: BLE001 - граница UI: раздел не падает из-за куратора
        _log.warning(
            'workspace: обзор куратора скиллов не прочитан',
            extra={'user_id': user_id, 'action': 'load_skill_curator_overview', 'error_type': type(exc).__name__},
        )
        reset_skill_curator_state(view)
        return
    apply_skill_curator_overview(view, overview, locale=locale)
    if not view.memory_skill_curator_enabled:
        return
    try:
        status = await facade.skill_curation_status(user_id)
    except Exception as exc:  # noqa: BLE001 - статус куратора не должен ронять раздел
        _log.warning(
            'workspace: статус куратора скиллов не прочитан',
            extra={'user_id': user_id, 'action': 'skill_curation_status', 'error_type': type(exc).__name__},
        )
        return
    _apply_curation_status(view, status, clear_when_empty=True)


async def load_skill_proposals(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    keep_notice: bool = False,
) -> None:
    """Прочитать предложения куратора владельца с учётом выбранного фильтра."""
    locale = locale_of(view)
    if not view.memory_enabled or not view.memory_skill_curator_enabled:
        view.memory_skill_proposals = []
        view.memory_skill_proposals_loading = False
        view.memory_skill_proposals_loaded = False
        _clear_proposal_selection(view)
        return
    facade = _facade(container)
    status = None if view.memory_skill_proposal_filter in {'', 'all'} else view.memory_skill_proposal_filter
    view.memory_skill_proposals_loading = True
    try:
        items = await facade.list_skill_proposals(user_id, status=status, limit=_SKILL_PROPOSAL_LIMIT)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'workspace: предложения куратора скиллов не прочитаны',
            extra={'user_id': user_id, 'action': 'load_skill_proposals', 'error_type': type(exc).__name__},
        )
        if not (keep_notice and view.memory_notice):
            set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposals_error', locale), 'error')
        view.memory_skill_proposals = []
        view.memory_skill_proposals_loaded = False
        _clear_proposal_selection(view)
        return
    finally:
        view.memory_skill_proposals_loading = False
    view.memory_skill_proposals = [skill_proposal_row(item, locale=locale) for item in items]
    view.memory_skill_proposals_loaded = True
    ids = {row['proposal_id'] for row in view.memory_skill_proposals}
    if view.memory_skill_proposal_id and view.memory_skill_proposal_id not in ids:
        _clear_proposal_selection(view)


async def set_skill_proposal_filter(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    value: str | list[str],
) -> None:
    """Сменить фильтр статуса предложений и перечитать список."""
    normalized = normalize_skill_proposal_filter(value)
    if normalized != view.memory_skill_proposal_filter:
        view.memory_skill_proposal_filter = normalized
        _clear_proposal_selection(view)
    await load_skill_proposals(view, container, user_id=user_id)


async def select_skill_proposal(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    proposal_id: str,
) -> None:
    """Загрузить детальное представление и diff предложения; чужое неотличимо от отсутствия."""
    locale = locale_of(view)
    target = str(proposal_id or '').strip()
    if not target or not view.memory_skill_curator_enabled:
        return
    facade = _facade(container)
    view.memory_skill_proposal_id = target
    view.memory_skill_proposal_loading = True
    view.memory_skill_proposal_editing = False
    view.memory_skill_proposal_detail = {}
    view.memory_skill_proposal_diff = []
    try:
        detail = await facade.get_skill_proposal(user_id, target)
        diff = await facade.skill_proposal_diff(user_id, target)
    except NotFoundError as exc:
        _log.warning(
            'workspace: предложение скилла недоступно',
            extra={'user_id': user_id, 'action': 'select_skill_proposal', 'error_type': type(exc).__name__},
        )
        _clear_proposal_selection(view)
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_unavailable', locale), 'error')
        return
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: предложение скилла не прочитано',
            extra={'user_id': user_id, 'action': 'select_skill_proposal', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        _clear_proposal_selection(view)
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposals_error', locale), 'error')
        return
    finally:
        view.memory_skill_proposal_loading = False
    view.memory_skill_proposal_detail = skill_proposal_detail_view(
        detail,
        locale=locale,
        preview_slug=diff.preview_skill_id,
    )
    view.memory_skill_proposal_diff = skill_proposal_diff_rows(diff, locale=locale)


def open_proposal_edit(view: MemoryStateView) -> None:
    """Открыть форму правки выбранного pending-предложения с полями формы."""
    detail = view.memory_skill_proposal_detail
    if not view.memory_skill_proposal_id or detail.get('can_edit') != '1':
        return
    _clear_skill_form(view)
    view.memory_skill_proposal_editing = True
    view.memory_skill_name = detail.get('name', '')
    view.memory_skill_description = detail.get('description', '')
    view.memory_skill_when_to_use = detail.get('when_to_use', '')
    view.memory_skill_when_not_to_use = detail.get('when_not_to_use', '')
    view.memory_skill_steps = detail.get('steps_text', '')
    view.memory_skill_boundaries = detail.get('boundaries', '')
    view.memory_skill_verification = detail.get('verification', '')


def close_proposal_edit(view: MemoryStateView) -> None:
    """Закрыть форму правки предложения без изменения данных."""
    view.memory_skill_proposal_editing = False
    _clear_skill_form(view)


async def _reload_after_action(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    proposal_id: str,
    reload_skills: bool,
) -> None:
    """Перечитать список, скиллы и выбранное предложение после решения."""
    if reload_skills:
        await load_skills(view, container, user_id=user_id)
    await load_skill_proposals(view, container, user_id=user_id, keep_notice=True)
    await select_skill_proposal(view, container, user_id=user_id, proposal_id=proposal_id)


async def approve_skill_proposal(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    proposal_id: str,
) -> None:
    """Применить pending-предложение после явного клика и обновить списки."""
    locale = locale_of(view)
    target = str(proposal_id or '').strip()
    if not target:
        return
    try:
        await _facade(container).approve_skill_proposal(user_id, target)
    except VersionConflictError as exc:
        _log.warning(
            'workspace: применение предложения скилла отклонено конфликтом',
            extra={'user_id': user_id, 'action': 'approve_skill_proposal', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_conflict', locale), 'error')
        await _reload_after_action(
            view,
            container,
            user_id=user_id,
            proposal_id=target,
            reload_skills=False,
        )
        return
    except NotFoundError as exc:
        _log.warning(
            'workspace: предложение скилла исчезло до применения',
            extra={'user_id': user_id, 'action': 'approve_skill_proposal', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_unavailable', locale), 'error')
        _clear_proposal_selection(view)
        await load_skill_proposals(view, container, user_id=user_id, keep_notice=True)
        return
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: предложение скилла не применено',
            extra={'user_id': user_id, 'action': 'approve_skill_proposal', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', skill_proposal_error(exc, locale), 'error')
        return
    set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_approved', locale), 'success')
    _log.info(
        'workspace: предложение скилла применено пользователем',
        extra={'user_id': user_id, 'action': 'approve_skill_proposal'},
    )
    await _reload_after_action(
        view,
        container,
        user_id=user_id,
        proposal_id=target,
        reload_skills=True,
    )


async def reject_skill_proposal(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    proposal_id: str,
) -> None:
    """Отклонить pending-предложение, не изменяя скиллы владельца."""
    locale = locale_of(view)
    target = str(proposal_id or '').strip()
    if not target:
        return
    try:
        await _facade(container).reject_skill_proposal(user_id, target)
    except VersionConflictError as exc:
        _log.warning(
            'workspace: отклонение предложения скилла отклонено конфликтом',
            extra={'user_id': user_id, 'action': 'reject_skill_proposal', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_conflict', locale), 'error')
        await _reload_after_action(
            view,
            container,
            user_id=user_id,
            proposal_id=target,
            reload_skills=False,
        )
        return
    except NotFoundError as exc:
        _log.warning(
            'workspace: предложение скилла исчезло до отклонения',
            extra={'user_id': user_id, 'action': 'reject_skill_proposal', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_unavailable', locale), 'error')
        _clear_proposal_selection(view)
        await load_skill_proposals(view, container, user_id=user_id, keep_notice=True)
        return
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: предложение скилла не отклонено',
            extra={'user_id': user_id, 'action': 'reject_skill_proposal', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', skill_proposal_error(exc, locale), 'error')
        return
    set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_rejected', locale), 'success')
    _log.info(
        'workspace: предложение скилла отклонено',
        extra={'user_id': user_id, 'action': 'reject_skill_proposal'},
    )
    await _reload_after_action(
        view,
        container,
        user_id=user_id,
        proposal_id=target,
        reload_skills=False,
    )


async def rollback_skill_proposal(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    proposal_id: str,
) -> None:
    """Откатить применённое предложение; конфликт с правкой пользователя не затирает её."""
    locale = locale_of(view)
    target = str(proposal_id or '').strip()
    if not target:
        return
    try:
        await _facade(container).rollback_skill_proposal(user_id, target)
    except VersionConflictError as exc:
        _log.warning(
            'workspace: откат предложения скилла отклонён конфликтом',
            extra={'user_id': user_id, 'action': 'rollback_skill_proposal', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_conflict', locale), 'error')
        await _reload_after_action(
            view,
            container,
            user_id=user_id,
            proposal_id=target,
            reload_skills=False,
        )
        return
    except NotFoundError as exc:
        _log.warning(
            'workspace: предложение скилла исчезло до отката',
            extra={'user_id': user_id, 'action': 'rollback_skill_proposal', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_unavailable', locale), 'error')
        _clear_proposal_selection(view)
        await load_skill_proposals(view, container, user_id=user_id, keep_notice=True)
        return
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: предложение скилла не откачено',
            extra={'user_id': user_id, 'action': 'rollback_skill_proposal', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', skill_proposal_error(exc, locale), 'error')
        return
    set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_rolled_back', locale), 'success')
    _log.info(
        'workspace: предложение скилла откачено',
        extra={'user_id': user_id, 'action': 'rollback_skill_proposal'},
    )
    await _reload_after_action(
        view,
        container,
        user_id=user_id,
        proposal_id=target,
        reload_skills=True,
    )


async def save_proposal_edit(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
) -> None:
    """Сохранить правку только полей формы pending-предложения через фасад."""
    locale = locale_of(view)
    target = view.memory_skill_proposal_id.strip()
    if not target:
        return
    fields = UserSkillFields.from_form(
        name=view.memory_skill_name,
        description=view.memory_skill_description,
        when_to_use=view.memory_skill_when_to_use,
        when_not_to_use=view.memory_skill_when_not_to_use,
        steps=view.memory_skill_steps,
        boundaries=view.memory_skill_boundaries,
        verification=view.memory_skill_verification,
    )
    facade = _facade(container)
    try:
        detail = await facade.edit_skill_proposal(user_id, target, fields)
        diff = await facade.skill_proposal_diff(user_id, target)
    except VersionConflictError as exc:
        _log.warning(
            'workspace: правка предложения скилла отклонена конфликтом',
            extra={'user_id': user_id, 'action': 'edit_skill_proposal', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_conflict', locale), 'error')
        close_proposal_edit(view)
        await load_skill_proposals(view, container, user_id=user_id, keep_notice=True)
        return
    except NotFoundError as exc:
        _log.warning(
            'workspace: предложение скилла исчезло до правки',
            extra={'user_id': user_id, 'action': 'edit_skill_proposal', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_unavailable', locale), 'error')
        _clear_proposal_selection(view)
        await load_skill_proposals(view, container, user_id=user_id, keep_notice=True)
        return
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: предложение скилла не изменено',
            extra={'user_id': user_id, 'action': 'edit_skill_proposal', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', skill_proposal_error(exc, locale), 'error')
        return
    view.memory_skill_proposal_detail = skill_proposal_detail_view(
        detail,
        locale=locale,
        preview_slug=diff.preview_skill_id,
    )
    view.memory_skill_proposal_diff = skill_proposal_diff_rows(diff, locale=locale)
    close_proposal_edit(view)
    set_section_notice(view, 'memory', resolve('workspace.memory.skill_proposal_edit_saved', locale), 'success')
    _log.info(
        'workspace: предложение скилла изменено пользователем',
        extra={'user_id': user_id, 'action': 'edit_skill_proposal'},
    )
    await load_skill_proposals(view, container, user_id=user_id, keep_notice=True)


async def request_skill_curation(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
) -> None:
    """Поставить ручную задачу анализа диалогов; исход показывается честно."""
    locale = locale_of(view)
    if not view.memory_enabled or not view.memory_skill_curator_enabled or view.memory_skill_curator_paused:
        return
    if view.memory_skill_curation_status in _ACTIVE_STATUSES:
        return
    try:
        result = await _facade(container).request_skill_curation(user_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: ручной анализ диалогов не запрошен',
            extra={'user_id': user_id, 'action': 'request_skill_curation', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(
            view,
            'memory',
            skill_proposal_error(exc, locale, fallback_key='workspace.memory.skill_curation_failed'),
            'error',
        )
        return
    outcome = str(getattr(result, 'outcome', '') or '').strip().lower()
    job_id = str(getattr(result, 'job_id', '') or '')
    status = str(getattr(result, 'status', '') or '')
    error_code = str(getattr(result, 'error_code', '') or '')
    if outcome in {'queued', 'already_running'}:
        view.memory_skill_curation_job_id = job_id
        view.memory_skill_curation_status = status or ('pending' if outcome == 'queued' else 'running')
        view.memory_skill_curation_error_code = error_code
        view.memory_skill_curation_polls = 0
        view.memory_skill_curation_poll_errors = 0
        view.memory_skill_curation_polling = view.memory_skill_curation_status in _ACTIVE_STATUSES
        key = (
            'workspace.memory.skill_curation_queued'
            if outcome == 'queued'
            else 'workspace.memory.skill_curation_already_running'
        )
        set_section_notice(view, 'memory', resolve(key, locale), 'info')
        _log.info(
            'workspace: анализ диалогов для скиллов запрошен',
            extra={
                'user_id': user_id,
                'action': 'request_skill_curation',
                'outcome': outcome,
                'status': view.memory_skill_curation_status,
            },
        )
        return
    view.memory_skill_curation_polling = False
    view.memory_skill_curation_polls = 0
    view.memory_skill_curation_poll_errors = 0
    if outcome == 'paused':
        view.memory_skill_curation_status = ''
        view.memory_skill_curation_job_id = ''
        view.memory_skill_curation_error_code = ''
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_curation_paused', locale), 'info')
    elif outcome == 'disabled':
        view.memory_skill_curation_status = ''
        view.memory_skill_curation_job_id = ''
        view.memory_skill_curation_error_code = ''
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_curation_disabled', locale), 'info')
    elif outcome == 'failed':
        view.memory_skill_curation_status = status or 'failed'
        view.memory_skill_curation_job_id = job_id
        view.memory_skill_curation_error_code = error_code
        set_section_notice(view, 'memory', skill_curation_error(error_code, locale), 'error')
        _log.warning(
            'workspace: анализ диалогов для скиллов не запущен',
            extra={
                'user_id': user_id,
                'action': 'request_skill_curation',
                'outcome': outcome,
                'error_code': error_code or None,
            },
        )
    else:
        view.memory_skill_curation_status = status
        view.memory_skill_curation_job_id = job_id
        view.memory_skill_curation_error_code = error_code
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_curation_failed', locale), 'error')
        _log.warning(
            'workspace: неизвестный исход заявки куратора скиллов',
            extra={'user_id': user_id, 'action': 'request_skill_curation', 'outcome': outcome or None},
        )


async def poll_skill_curation(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
) -> None:
    """Опросить статус задачи куратора скиллов до терминала и обновить данные."""
    locale = locale_of(view)
    if not view.memory_enabled or not view.memory_skill_curation_polling:
        return
    if view.memory_skill_curation_status not in _ACTIVE_STATUSES:
        view.memory_skill_curation_polling = False
        return
    if view.memory_skill_curation_polls >= SKILL_CURATION_MAX_POLLS:
        view.memory_skill_curation_polling = False
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_curation_still_running', locale), 'info')
        return
    facade = _facade(container)
    view.memory_skill_curation_polls += 1
    try:
        result = await facade.skill_curation_status(user_id)
    except Exception as exc:  # noqa: BLE001 - тихий опрос не должен ломать раздел
        view.memory_skill_curation_poll_errors += 1
        _log.warning(
            'workspace: статус куратора скиллов не обновлён',
            extra={'user_id': user_id, 'action': 'poll_skill_curation', 'error_type': type(exc).__name__},
        )
        if view.memory_skill_curation_poll_errors >= SKILL_CURATION_MAX_POLL_ERRORS:
            view.memory_skill_curation_polling = False
            set_section_notice(
                view,
                'memory',
                resolve('workspace.memory.skill_curation_status_unavailable', locale),
                'error',
            )
        return
    view.memory_skill_curation_poll_errors = 0
    previous = view.memory_skill_curation_status
    status = _apply_curation_status(view, result, clear_when_empty=True)
    if previous not in _ACTIVE_STATUSES or status not in _TERMINAL_STATUSES:
        return
    await _announce_curation_terminal(view, status, locale=locale, user_id=user_id)
    try:
        overview = await facade.skill_curator_overview(user_id)
    except Exception as exc:  # noqa: BLE001 - обзор обновится при следующем входе
        _log.warning(
            'workspace: обзор куратора скиллов не обновлён после терминала',
            extra={'user_id': user_id, 'action': 'poll_skill_curation', 'error_type': type(exc).__name__},
        )
    else:
        apply_skill_curator_overview(view, overview, locale=locale)
    if view.memory_skill_proposals_loaded:
        await load_skill_proposals(view, container, user_id=user_id, keep_notice=True)


async def _announce_curation_terminal(
    view: MemoryStateView,
    status: str,
    *,
    locale: str,
    user_id: str,
) -> None:
    """Показать честный терминальный исход анализа диалогов и записать лог."""
    job_id = view.memory_skill_curation_job_id or None
    if status == 'completed':
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_curation_completed', locale), 'success')
        _log.info(
            'workspace: скиллы актуализированы куратором',
            extra={'user_id': user_id, 'action': 'skill_curation_result', 'status': status, 'job_id': job_id},
        )
    elif status == 'no_changes':
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_curation_no_changes', locale), 'info')
        _log.info(
            'workspace: анализ диалогов завершён без изменений',
            extra={'user_id': user_id, 'action': 'skill_curation_result', 'status': status, 'job_id': job_id},
        )
    elif status == 'discarded':
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_curation_discarded', locale), 'info')
        _log.warning(
            'workspace: задача куратора скиллов устарела',
            extra={'user_id': user_id, 'action': 'skill_curation_result', 'status': status, 'job_id': job_id},
        )
    elif status == 'failed':
        set_section_notice(
            view,
            'memory',
            skill_curation_error(view.memory_skill_curation_error_code, locale),
            'error',
        )
        _log.warning(
            'workspace: задача куратора скиллов завершилась ошибкой',
            extra={
                'user_id': user_id,
                'action': 'skill_curation_result',
                'status': status,
                'job_id': job_id,
                'error_code': view.memory_skill_curation_error_code or None,
            },
        )
