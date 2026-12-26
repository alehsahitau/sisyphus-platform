"""Пользовательские скиллы раздела памяти: список, форма и мутации."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from src.application.errors import VersionConflictError
from src.application.user_skills.dto import UserSkillFields
from src.ui_reflex.i18n import resolve
from src.ui_reflex.projection import memory_skill_row
from src.ui_reflex.workspace.sections._common import locale_of, set_section_notice
from src.ui_reflex.workspace.sections.errors import memory_skill_error
from src.ui_reflex.workspace.sections.memory_view import MemoryStateView, _facade

if TYPE_CHECKING:
    from src.bootstrap import AppContainer

__all__ = [
    'close_skill_form',
    'delete_skill',
    'load_skills',
    'open_skill_form',
    'save_skill',
    'start_new_skill',
]

_log = logging.getLogger(__name__)


def _clear_skill_form(view: MemoryStateView) -> None:
    """Закрыть форму скилла и очистить черновик полей."""
    view.memory_skill_editing = False
    view.memory_skill_original_id = ''
    view.memory_skill_revision = ''
    view.memory_skill_name = ''
    view.memory_skill_description = ''
    view.memory_skill_when_to_use = ''
    view.memory_skill_when_not_to_use = ''
    view.memory_skill_steps = ''
    view.memory_skill_boundaries = ''
    view.memory_skill_verification = ''


async def load_skills(view: MemoryStateView, container: AppContainer | Any, *, user_id: str) -> None:
    """Прочитать пользовательские скиллы владельца; при выключенном слое — пусто."""
    locale = locale_of(view)
    if not view.memory_user_skills_enabled:
        view.memory_skills = []
        view.memory_skills_loaded = True
        _clear_skill_form(view)
        return
    view.memory_skills_loading = True
    try:
        skills = await _facade(container).list_skills(user_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'workspace: скиллы не прочитаны',
            extra={'user_id': user_id, 'action': 'load_skills', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.error_skills_load_failed', locale), 'error')
        view.memory_skills = []
        view.memory_skills_loaded = False
        return
    finally:
        view.memory_skills_loading = False
    view.memory_skills = [memory_skill_row(view_item) for view_item in skills]
    view.memory_skills_loaded = True


def open_skill_form(view: MemoryStateView, skill_id: str) -> None:
    """Открыть форму правки скилла из уже загруженной строки списка."""
    target = str(skill_id or '').strip()
    item = next((row for row in view.memory_skills if row['skill_id'] == target), None)
    if item is None:
        return
    view.memory_skill_proposal_editing = False
    view.memory_skill_editing = True
    view.memory_skill_original_id = item['skill_id']
    view.memory_skill_revision = item['revision']
    view.memory_skill_name = item['title']
    view.memory_skill_description = item['description']
    view.memory_skill_when_to_use = item['when_to_use']
    view.memory_skill_when_not_to_use = item['when_not_to_use']
    view.memory_skill_steps = item['steps_text']
    view.memory_skill_boundaries = item['boundaries']
    view.memory_skill_verification = item['verification']


def start_new_skill(view: MemoryStateView) -> None:
    """Открыть пустую форму нового скилла."""
    _clear_skill_form(view)
    view.memory_skill_editing = True
    view.memory_skill_proposal_editing = False


def close_skill_form(view: MemoryStateView) -> None:
    """Закрыть форму скилла без сохранения."""
    _clear_skill_form(view)


async def save_skill(view: MemoryStateView, container: AppContainer | Any, *, user_id: str) -> None:
    """Сохранить пользовательский скилл и обновить список."""
    locale = locale_of(view)
    fields = UserSkillFields.from_form(
        name=view.memory_skill_name,
        description=view.memory_skill_description,
        when_to_use=view.memory_skill_when_to_use,
        when_not_to_use=view.memory_skill_when_not_to_use,
        steps=view.memory_skill_steps,
        boundaries=view.memory_skill_boundaries,
        verification=view.memory_skill_verification,
    )
    skill_id = view.memory_skill_original_id or None
    expected = view.memory_skill_revision if skill_id is not None else None
    try:
        await _facade(container).save_skill(
            user_id,
            skill_id=skill_id,
            fields=fields,
            expected_revision=expected or None,
        )
    except VersionConflictError as exc:
        _log.warning(
            'workspace: скилл изменён конкурентно',
            extra={'user_id': user_id, 'action': 'save_skill', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_conflict', locale), 'error')
        _clear_skill_form(view)
        await load_skills(view, container, user_id=user_id)
        return
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'action': 'save_skill', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', memory_skill_error(exc, locale), 'error')
        return
    set_section_notice(view, 'memory', resolve('workspace.memory.skill_saved', locale), 'success')
    _clear_skill_form(view)
    await load_skills(view, container, user_id=user_id)


async def delete_skill(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    skill_id: str,
    revision: str,
) -> None:
    """Удалить пользовательский скилл владельца после подтверждения."""
    locale = locale_of(view)
    target = str(skill_id or '').strip()
    if not target:
        return
    try:
        await _facade(container).delete_skill(
            user_id,
            skill_id=target,
            expected_revision=str(revision or '') or None,
        )
    except VersionConflictError as exc:
        _log.warning(
            'workspace: удаление скилла отклонено конфликтом',
            extra={'user_id': user_id, 'action': 'delete_skill', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.skill_conflict', locale), 'error')
        await load_skills(view, container, user_id=user_id)
        return
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'action': 'delete_skill', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', memory_skill_error(exc, locale), 'error')
        return
    if view.memory_skill_original_id == target:
        _clear_skill_form(view)
    set_section_notice(view, 'memory', resolve('workspace.memory.skill_deleted', locale), 'success')
    await load_skills(view, container, user_id=user_id)
