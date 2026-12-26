"""Read-модель и действия раздела «Память»: файлы, ревизии, inbox, скиллы и куратор.

UI не исполняет граф и не читает хранилище напрямую: обзор, снимки файлов,
diff, inbox и скиллы приходят из прикладного фасада, а куратор ставится в
durable-очередь через use case. Любая ошибка остаётся локальным сообщением
раздела с безопасным текстом, без содержимого файлов и PII в логах.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from src.application.errors import NotFoundError, VersionConflictError
from src.ui_reflex.i18n import format_short_datetime, resolve
from src.ui_reflex.projection import (
    memory_diff_rows,
    memory_file_row,
    memory_inbox_row,
    memory_revision_row,
)
from src.ui_reflex.workspace.derivations import normalize_memory_tab
from src.ui_reflex.workspace.sections import memory_skill_proposals as skill_proposals_section
from src.ui_reflex.workspace.sections._common import locale_of, set_section_notice
from src.ui_reflex.workspace.sections.errors import memory_curation_error, memory_form_error
from src.ui_reflex.workspace.sections.memory_skills import (
    _clear_skill_form,
    close_skill_form,
    delete_skill,
    load_skills,
    open_skill_form,
    save_skill,
    start_new_skill,
)
from src.ui_reflex.workspace.sections.memory_view import MemoryStateView, _facade

if TYPE_CHECKING:
    from src.bootstrap import AppContainer

__all__ = [
    'MemoryStateView',
    'apply_route_query',
    'close_skill_form',
    'delete_file',
    'delete_skill',
    'discard_inbox_item',
    'ensure_tab_loaded',
    'forget_all',
    'load_history',
    'load_inbox',
    'load_memory_section',
    'load_overview',
    'load_skills',
    'open_file',
    'open_skill_form',
    'poll_curation',
    'refresh_file',
    'request_curation',
    'restore_revision',
    'save_file',
    'save_skill',
    'select_revision',
    'set_controls',
    'start_new_file',
    'start_new_skill',
]

_log = logging.getLogger(__name__)

#: Активные статусы durable-задачи куратора: пока они идут, UI опрашивает статус.
_ACTIVE_CURATION_STATUSES = frozenset({'pending', 'running'})
_TERMINAL_CURATION_STATUSES = frozenset({'completed', 'no_changes', 'discarded', 'failed'})

#: Число быстрых опросов после запуска, затем интервал растёт до медленного.
CURATION_FAST_POLLS = 20
#: Предел опросов: дальше UI честно перестаёт опрашивать и просит обновить позже.
CURATION_MAX_POLLS = 300
#: Предел подряд идущих отказов запроса статуса.
CURATION_MAX_POLL_ERRORS = 5


def _datetime_fields(value: Any, locale: str) -> tuple[str, str]:
    """Собрать строку и ISO-момент для даты из DTO; пустое значение даёт пустые строки."""
    parsed: datetime | None = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            _log.debug('workspace: дата в формате ISO не распознана', extra={'error_type': 'ValueError'})
            parsed = None
    if parsed is None:
        return '', ''
    return format_short_datetime(parsed, locale), parsed.isoformat()


def _parse_revision_id(raw: str) -> int | None:
    """Разобрать номер ревизии из недоверенного id вкладки; иначе `None`."""
    value = str(raw or '').strip()
    if not value.isdigit():
        return None
    parsed = int(value)
    return parsed if parsed > 0 else None


def _clear_file_editor(view: MemoryStateView) -> None:
    """Закрыть редактор файла: выбор, черновик, ревизия и признак конфликта."""
    view.memory_selected_path = ''
    view.memory_editor_path = ''
    view.memory_editor_content = ''
    view.memory_editor_initial = ''
    view.memory_editor_is_new = False
    view.memory_file_revision = 0
    view.memory_editor_size_bytes = 0
    view.memory_file_conflict = False


def _mark_selected_file(view: MemoryStateView, path: str) -> None:
    """Пересобрать признаки выбора файлов, не меняя источник по ссылке."""
    view.memory_files = [{**item, 'is_selected': '1' if item['path'] == path else '0'} for item in view.memory_files]


def _apply_overview(view: MemoryStateView, overview: Any, *, locale: str) -> None:
    """Записать обзор памяти в JSON-примитивы состояния и согласовать выбор файла."""
    view.memory_enabled = bool(getattr(overview, 'enabled', False))
    view.memory_curator_enabled = bool(getattr(overview, 'curator_enabled', False))
    view.memory_user_skills_enabled = bool(getattr(overview, 'user_skills_enabled', False))
    view.memory_active_revision = int(getattr(overview, 'active_revision', 0) or 0)
    view.memory_read_paused = bool(getattr(overview, 'read_paused', False))
    view.memory_update_paused = bool(getattr(overview, 'update_paused', False))
    view.memory_inbox_count = int(getattr(overview, 'inbox_count', 0) or 0)
    view.memory_max_file_bytes = int(getattr(overview, 'max_file_bytes', 0) or 0)
    view.memory_core_max_chars = int(getattr(overview, 'core_max_chars', 0) or 0)
    view.memory_history_limit = int(getattr(overview, 'history_limit', 0) or 0)
    view.memory_history_retention_days = int(getattr(overview, 'history_retention_days', 0) or 0)
    curated_at, curated_iso = _datetime_fields(getattr(overview, 'last_curated_at', None), locale)
    view.memory_last_curated_at = curated_at
    view.memory_last_curated_at_iso = curated_iso
    if not view.memory_enabled:
        view.memory_files = []
        _clear_file_editor(view)
        view.memory_history = []
        view.memory_history_loaded = False
        view.memory_selected_revision = 0
        view.memory_diff = []
        view.memory_diff_can_restore = False
        view.memory_inbox = []
        view.memory_inbox_count = 0
        view.memory_inbox_loaded = False
        view.memory_skills = []
        view.memory_skills_loaded = False
        _clear_skill_form(view)
        view.memory_curation_status = ''
        view.memory_curation_job_id = ''
        view.memory_curation_error_code = ''
        view.memory_curation_polling = False
        skill_proposals_section.reset_skill_curator_state(view)
        return
    files = tuple(getattr(overview, 'files', ()) or ())
    view.memory_files = [
        memory_file_row(meta, selected=meta.path == view.memory_selected_path, locale=locale) for meta in files
    ]
    paths = {meta.path for meta in files}
    if view.memory_selected_path and view.memory_selected_path not in paths and not view.memory_editor_is_new:
        _clear_file_editor(view)


async def load_overview(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    keep_notice: bool = False,
) -> None:
    """Прочитать обзор памяти владельца и обновить метаданные файлов."""
    locale = locale_of(view)
    try:
        overview = await _facade(container).overview(user_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'workspace: память не прочитана',
            extra={'user_id': user_id, 'action': 'load_overview', 'error_type': type(exc).__name__},
        )
        if not keep_notice or not view.memory_notice:
            set_section_notice(view, 'memory', resolve('workspace.memory.error_load_failed', locale), 'error')
        view.memory_load_error = True
        return
    _apply_overview(view, overview, locale=locale)
    view.memory_loaded = True
    view.memory_load_error = False


def _apply_curation_result(view: MemoryStateView, result: Any, *, locale: str, clear_when_empty: bool = False) -> str:
    """Записать статус задачи куратора; вернуть фактический статус."""
    status = str(getattr(result, 'status', '') or '')
    job_id = str(getattr(result, 'job_id', '') or '')
    error_code = str(getattr(result, 'error_code', '') or '')
    if status or clear_when_empty:
        view.memory_curation_status = status
        view.memory_curation_job_id = job_id
        view.memory_curation_error_code = error_code
    elif job_id:
        view.memory_curation_job_id = job_id
    if status in _ACTIVE_CURATION_STATUSES:
        view.memory_curation_polling = True
        view.memory_curation_poll_errors = 0
    elif status in _TERMINAL_CURATION_STATUSES or clear_when_empty or not status:
        view.memory_curation_polling = False
    last_curated = getattr(result, 'last_curated_at', None)
    if last_curated is not None:
        curated_at, curated_iso = _datetime_fields(last_curated, locale)
        view.memory_last_curated_at = curated_at
        view.memory_last_curated_at_iso = curated_iso
    return status


async def load_memory_section(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    keep_notice: bool = False,
) -> None:
    """Прочитать раздел памяти: обзор, статус куратора и выбранную вкладку."""
    await load_overview(view, container, user_id=user_id, keep_notice=keep_notice)
    if not view.memory_enabled:
        return
    await skill_proposals_section.load_skill_curator_overview(view, container, user_id=user_id)
    query = getattr(container, 'get_memory_curation_status_query', None)
    if query is not None:
        try:
            result = await query.execute(user_id=user_id)
        except Exception as exc:  # noqa: BLE001 - статус куратора не должен ронять раздел
            _log.warning(
                'workspace: статус актуализации памяти не прочитан',
                extra={'user_id': user_id, 'action': 'curation_status', 'error_type': type(exc).__name__},
            )
        else:
            _apply_curation_result(view, result, locale=locale_of(view), clear_when_empty=True)


async def ensure_tab_loaded(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    tab: str,
) -> None:
    """Догрузить данные вкладки при первом открытии, не перечитывая готовое."""
    if not view.memory_enabled:
        return
    if tab == 'history' and not view.memory_history_loaded:
        await load_history(view, container, user_id=user_id)
    elif tab == 'inbox' and not view.memory_inbox_loaded:
        await load_inbox(view, container, user_id=user_id)
    elif tab == 'skills':
        if not view.memory_skills_loaded:
            await load_skills(view, container, user_id=user_id)
        if not view.memory_skill_proposals_loaded and view.memory_skill_curator_enabled:
            await skill_proposals_section.load_skill_proposals(view, container, user_id=user_id)


async def apply_route_query(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    tab: str,
    revision: str,
    proposal: str = '',
) -> None:
    """Применить query уведомления/ссылки: вкладка, ревизия истории и предложение скилла."""
    if not view.memory_enabled:
        return
    normalized = normalize_memory_tab(tab) if tab else None
    if normalized is not None:
        view.memory_tab = normalized
    if proposal:
        view.memory_tab = 'skills'
    target_tab = normalized or view.memory_tab
    if proposal:
        target_tab = 'skills'
    await ensure_tab_loaded(view, container, user_id=user_id, tab=target_tab)
    if target_tab == 'history' and revision:
        parsed = _parse_revision_id(revision)
        if parsed is not None:
            await select_revision(view, container, user_id=user_id, revision_id=str(parsed))
    if proposal and view.memory_skill_curator_enabled:
        await skill_proposals_section.select_skill_proposal(
            view,
            container,
            user_id=user_id,
            proposal_id=proposal,
        )


async def open_file(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    path: str,
) -> None:
    """Открыть файл активной ревизии в редакторе."""
    locale = locale_of(view)
    try:
        snapshot = await _facade(container).read_file(user_id, path)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'workspace: файл памяти не прочитан',
            extra={'user_id': user_id, 'action': 'read_file', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', memory_form_error(exc, locale), 'error')
        return
    view.memory_selected_path = snapshot.path
    view.memory_editor_path = snapshot.path
    view.memory_editor_content = snapshot.content
    view.memory_editor_initial = snapshot.content
    view.memory_editor_is_new = False
    view.memory_file_revision = int(snapshot.revision or 0)
    view.memory_editor_size_bytes = int(snapshot.size_bytes)
    view.memory_file_conflict = False
    _mark_selected_file(view, snapshot.path)


def start_new_file(view: MemoryStateView) -> None:
    """Подготовить редактор нового файла с ожидаемой активной ревизией."""
    view.memory_selected_path = ''
    view.memory_editor_path = ''
    view.memory_editor_content = ''
    view.memory_editor_initial = ''
    view.memory_editor_is_new = True
    view.memory_file_revision = view.memory_active_revision
    view.memory_editor_size_bytes = 0
    view.memory_file_conflict = False
    _mark_selected_file(view, '')


def close_file_editor(view: MemoryStateView) -> None:
    """Закрыть черновик нового файла без обращения к серверу."""
    _clear_file_editor(view)
    _mark_selected_file(view, '')


async def save_file(view: MemoryStateView, container: AppContainer | Any, *, user_id: str) -> None:
    """Сохранить файл памяти; конфликт версий оставляет данные и просит обновить."""
    locale = locale_of(view)
    path = (
        view.memory_editor_path.strip()
        if view.memory_editor_is_new
        else (view.memory_selected_path or view.memory_editor_path).strip()
    )
    if not path:
        set_section_notice(view, 'memory', resolve('workspace.memory.path_required', locale), 'error')
        return
    if view.memory_editor_is_new and any(item['path'] == path for item in view.memory_files):
        set_section_notice(view, 'memory', resolve('workspace.memory.duplicate_path', locale), 'error')
        return
    if not view.memory_editor_is_new and view.memory_editor_content == view.memory_editor_initial:
        return
    expected = view.memory_file_revision if view.memory_file_revision > 0 else None
    try:
        snapshot = await _facade(container).save_file(
            user_id,
            path=path,
            content=view.memory_editor_content,
            expected_revision=expected,
        )
    except VersionConflictError as exc:
        view.memory_file_conflict = True
        _log.warning(
            'workspace: сохранение файла памяти отклонено конфликтом',
            extra={'user_id': user_id, 'action': 'save_file', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.file_conflict', locale), 'error')
        return
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'action': 'save_file', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', memory_form_error(exc, locale), 'error')
        return
    saved = snapshot.files.get(path, view.memory_editor_content)
    view.memory_file_conflict = False
    view.memory_selected_path = path
    view.memory_editor_path = path
    view.memory_editor_is_new = False
    view.memory_editor_content = saved
    view.memory_editor_initial = saved
    view.memory_editor_size_bytes = len(saved.encode('utf-8'))
    view.memory_file_revision = int(snapshot.revision or 0)
    set_section_notice(view, 'memory', resolve('workspace.memory.file_saved', locale), 'success')
    await load_overview(view, container, user_id=user_id, keep_notice=True)


async def refresh_file(view: MemoryStateView, container: AppContainer | Any, *, user_id: str) -> None:
    """Явно перечитать файл после конфликта и принять новую ожидаемую ревизию."""
    locale = locale_of(view)
    if view.memory_editor_is_new:
        await load_overview(view, container, user_id=user_id, keep_notice=True)
        path = view.memory_editor_path.strip()
        file_paths = {item['path'] for item in view.memory_files}
        if path and path in file_paths:
            await open_file(view, container, user_id=user_id, path=path)
            return
        view.memory_file_revision = view.memory_active_revision
        view.memory_file_conflict = False
        set_section_notice(view, 'memory', resolve('workspace.memory.file_refreshed', locale), 'info')
        return
    path = (view.memory_selected_path or view.memory_editor_path).strip()
    if not path:
        await load_overview(view, container, user_id=user_id, keep_notice=True)
        return
    try:
        snapshot = await _facade(container).read_file(user_id, path)
    except NotFoundError as exc:
        _log.warning(
            'workspace: файл памяти исчез до обновления',
            extra={'user_id': user_id, 'action': 'refresh_file', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', memory_form_error(exc, locale), 'error')
        _clear_file_editor(view)
        await load_overview(view, container, user_id=user_id, keep_notice=True)
        return
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'action': 'refresh_file', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', memory_form_error(exc, locale), 'error')
        return
    view.memory_file_conflict = False
    view.memory_selected_path = snapshot.path
    view.memory_editor_path = snapshot.path
    view.memory_editor_content = snapshot.content
    view.memory_editor_initial = snapshot.content
    view.memory_editor_is_new = False
    view.memory_file_revision = int(snapshot.revision or 0)
    view.memory_editor_size_bytes = int(snapshot.size_bytes)
    set_section_notice(view, 'memory', resolve('workspace.memory.file_refreshed', locale), 'info')
    await load_overview(view, container, user_id=user_id, keep_notice=True)


async def delete_file(view: MemoryStateView, container: AppContainer | Any, *, user_id: str, path: str) -> None:
    """Удалить файл памяти новой ревизией после подтверждения пользователя."""
    locale = locale_of(view)
    target = str(path or '').strip()
    if not target:
        return
    expected = view.memory_file_revision if view.memory_file_revision > 0 else view.memory_active_revision or None
    try:
        await _facade(container).delete_file(user_id, path=target, expected_revision=expected)
    except VersionConflictError as exc:
        view.memory_file_conflict = True
        _log.warning(
            'workspace: удаление файла памяти отклонено конфликтом',
            extra={'user_id': user_id, 'action': 'delete_file', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.file_conflict', locale), 'error')
        return
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'action': 'delete_file', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', memory_form_error(exc, locale), 'error')
        return
    set_section_notice(view, 'memory', resolve('workspace.memory.file_deleted', locale), 'success')
    _clear_file_editor(view)
    await load_overview(view, container, user_id=user_id, keep_notice=True)
    if view.memory_history_loaded:
        await load_history(view, container, user_id=user_id)


async def load_history(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
) -> None:
    """Прочитать ревизии владельца от новых к старым и обновить выбор."""
    locale = locale_of(view)
    view.memory_history_loading = True
    try:
        summaries = await _facade(container).list_revisions(user_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'workspace: история памяти не прочитана',
            extra={'user_id': user_id, 'action': 'load_history', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.error_history_load_failed', locale), 'error')
        view.memory_history_loaded = False
        view.memory_history = []
        view.memory_selected_revision = 0
        view.memory_diff = []
        view.memory_diff_can_restore = False
        return
    finally:
        view.memory_history_loading = False
    view.memory_history = [memory_revision_row(summary, locale=locale) for summary in summaries]
    view.memory_history_loaded = True
    ids = {item['revision_id'] for item in view.memory_history}
    if view.memory_selected_revision and str(view.memory_selected_revision) in ids:
        selected = next(
            item for item in view.memory_history if item['revision_id'] == str(view.memory_selected_revision)
        )
        view.memory_diff_can_restore = selected['is_active'] != '1'
    else:
        view.memory_selected_revision = 0
        view.memory_diff = []
        view.memory_diff_can_restore = False


async def select_revision(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    revision_id: str,
) -> None:
    """Показать diff выбранной ревизии относительно её родителя."""
    locale = locale_of(view)
    parsed = _parse_revision_id(revision_id)
    if parsed is None:
        set_section_notice(view, 'memory', resolve('workspace.memory.error_diff_load_failed', locale), 'error')
        return
    view.memory_selected_revision = parsed
    view.memory_diff = []
    view.memory_diff_can_restore = False
    view.memory_diff_loading = True
    try:
        diff = await _facade(container).revision_diff(user_id, revision=parsed)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'workspace: сравнение ревизий памяти не построено',
            extra={'user_id': user_id, 'action': 'revision_diff', 'error_type': type(exc).__name__},
        )
        view.memory_selected_revision = 0
        set_section_notice(view, 'memory', resolve('workspace.memory.error_diff_load_failed', locale), 'error')
        return
    finally:
        view.memory_diff_loading = False
    view.memory_diff = memory_diff_rows(diff, locale=locale)
    selected = next(
        (item for item in view.memory_history if item['revision_id'] == str(parsed)),
        None,
    )
    view.memory_diff_can_restore = bool(selected is not None and selected['is_active'] != '1')


async def restore_revision(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    revision_id: str,
) -> None:
    """Откатить память к выбранной ревизии, создав новую активную ревизию."""
    locale = locale_of(view)
    parsed = _parse_revision_id(revision_id)
    if parsed is None:
        set_section_notice(view, 'memory', resolve('workspace.memory.error_restore_failed', locale), 'error')
        return
    try:
        await _facade(container).restore_revision(
            user_id,
            revision=parsed,
            expected_revision=view.memory_active_revision or None,
        )
    except VersionConflictError as exc:
        _log.warning(
            'workspace: откат ревизии памяти отклонён конфликтом',
            extra={'user_id': user_id, 'action': 'restore_revision', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.history_conflict', locale), 'error')
        await load_overview(view, container, user_id=user_id, keep_notice=True)
        await load_history(view, container, user_id=user_id)
        return
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'action': 'restore_revision', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', memory_form_error(exc, locale), 'error')
        return
    set_section_notice(view, 'memory', resolve('workspace.memory.revision_restored', locale), 'success')
    await load_overview(view, container, user_id=user_id, keep_notice=True)
    await load_history(view, container, user_id=user_id)
    if view.memory_selected_revision:
        await select_revision(
            view,
            container,
            user_id=user_id,
            revision_id=str(view.memory_selected_revision),
        )


async def load_inbox(view: MemoryStateView, container: AppContainer | Any, *, user_id: str) -> None:
    """Прочитать pending-предложения inbox владельца и обновить счётчик."""
    locale = locale_of(view)
    if not view.memory_enabled:
        view.memory_inbox = []
        view.memory_inbox_count = 0
        view.memory_inbox_loaded = True
        return
    view.memory_inbox_loading = True
    try:
        items = await _facade(container).list_inbox(user_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'workspace: предложения памяти не прочитаны',
            extra={'user_id': user_id, 'action': 'load_inbox', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.error_inbox_load_failed', locale), 'error')
        view.memory_inbox = []
        view.memory_inbox_count = 0
        view.memory_inbox_loaded = False
        return
    finally:
        view.memory_inbox_loading = False
    view.memory_inbox = [memory_inbox_row(item, locale=locale) for item in items]
    view.memory_inbox_count = len(view.memory_inbox)
    view.memory_inbox_loaded = True


async def discard_inbox_item(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    inbox_id: str,
) -> None:
    """Отклонить предложение inbox и обновить список со счётчиком."""
    locale = locale_of(view)
    target = str(inbox_id or '').strip()
    if not target:
        return
    try:
        await _facade(container).discard_inbox_item(user_id, target)
    except VersionConflictError as exc:
        _log.warning(
            'workspace: предложение inbox уже обработано',
            extra={'user_id': user_id, 'action': 'discard_inbox', 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.inbox_conflict', locale), 'error')
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'action': 'discard_inbox', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', memory_form_error(exc, locale), 'error')
    else:
        set_section_notice(view, 'memory', resolve('workspace.memory.inbox_discarded', locale), 'success')
    await load_inbox(view, container, user_id=user_id)


async def set_controls(
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
    read_paused: bool | None = None,
    update_paused: bool | None = None,
) -> None:
    """Сохранить паузы чтения и актуализации, показав фактическое состояние."""
    locale = locale_of(view)
    try:
        controls = await _facade(container).set_controls(
            user_id,
            read_paused=read_paused,
            update_paused=update_paused,
        )
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'action': 'set_controls', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', memory_form_error(exc, locale), 'error')
        return
    view.memory_read_paused = bool(controls.read_paused)
    view.memory_update_paused = bool(controls.update_paused)
    set_section_notice(view, 'memory', resolve('workspace.memory.notice_controls_saved', locale), 'success')


async def request_curation(  # noqa: PLR0915 - явная карта исходов заявки куратора без скрытых веток
    view: MemoryStateView,
    container: AppContainer | Any,
    *,
    user_id: str,
) -> None:
    """Поставить durable-задачу актуализации памяти в очередь, не исполняя граф."""
    locale = locale_of(view)
    if not view.memory_enabled or not view.memory_curator_enabled or view.memory_update_paused:
        return
    if view.memory_curation_status in _ACTIVE_CURATION_STATUSES:
        return
    use_case = getattr(container, 'request_memory_curation_use_case', None)
    if use_case is None:
        _log.warning(
            'workspace: заявка куратора памяти недоступна',
            extra={'user_id': user_id, 'action': 'request_curation', 'error_type': 'MissingUseCase'},
        )
        set_section_notice(view, 'memory', resolve('workspace.memory.curation_failed', locale), 'error')
        return
    try:
        result = await use_case.execute(user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'action': 'request_curation', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(
            view,
            'memory',
            memory_form_error(exc, locale, fallback_key='workspace.memory.curation_failed'),
            'error',
        )
        return
    outcome = str(getattr(result, 'outcome', '') or '').strip().lower()
    job_id = str(getattr(result, 'job_id', '') or '')
    status = str(getattr(result, 'status', '') or '')
    error_code = str(getattr(result, 'error_code', '') or '')
    if outcome in {'queued', 'already_running'}:
        view.memory_curation_job_id = job_id
        view.memory_curation_status = status or ('pending' if outcome == 'queued' else 'running')
        view.memory_curation_error_code = error_code
        view.memory_curation_polls = 0
        view.memory_curation_poll_errors = 0
        view.memory_curation_polling = view.memory_curation_status in _ACTIVE_CURATION_STATUSES
        key = 'workspace.memory.curation_queued' if outcome == 'queued' else 'workspace.memory.curation_already_running'
        set_section_notice(view, 'memory', resolve(key, locale), 'info')
        _log.info(
            'workspace: актуализация памяти запрошена',
            extra={
                'user_id': user_id,
                'action': 'request_curation',
                'outcome': outcome,
                'status': view.memory_curation_status,
            },
        )
        return
    view.memory_curation_polling = False
    view.memory_curation_polls = 0
    view.memory_curation_poll_errors = 0
    if outcome == 'no_input':
        view.memory_curation_status = ''
        view.memory_curation_job_id = ''
        view.memory_curation_error_code = ''
        set_section_notice(view, 'memory', resolve('workspace.memory.curation_no_input', locale), 'info')
    elif outcome == 'paused':
        view.memory_curation_status = ''
        view.memory_curation_job_id = ''
        view.memory_curation_error_code = ''
        set_section_notice(view, 'memory', resolve('workspace.memory.curation_paused', locale), 'info')
    elif outcome == 'disabled':
        view.memory_curation_status = ''
        view.memory_curation_job_id = ''
        view.memory_curation_error_code = ''
        set_section_notice(view, 'memory', resolve('workspace.memory.curation_disabled', locale), 'info')
    elif outcome == 'failed':
        view.memory_curation_status = status or 'failed'
        view.memory_curation_job_id = job_id
        view.memory_curation_error_code = error_code
        set_section_notice(view, 'memory', memory_curation_error(error_code, locale), 'error')
        _log.warning(
            'workspace: актуализация памяти не запущена',
            extra={
                'user_id': user_id,
                'action': 'request_curation',
                'outcome': outcome,
                'error_code': error_code or None,
            },
        )
    else:
        view.memory_curation_status = status
        view.memory_curation_job_id = job_id
        view.memory_curation_error_code = error_code
        set_section_notice(view, 'memory', resolve('workspace.memory.curation_failed', locale), 'error')
        _log.warning(
            'workspace: неизвестный исход заявки куратора памяти',
            extra={'user_id': user_id, 'action': 'request_curation', 'outcome': outcome or None},
        )


async def poll_curation(view: MemoryStateView, container: AppContainer | Any, *, user_id: str) -> None:
    """Опросить статус задачи куратора, пока она активна, и возобновить обзор в терминале."""
    locale = locale_of(view)
    if not view.memory_enabled or not view.memory_curation_polling:
        return
    if view.memory_curation_status not in _ACTIVE_CURATION_STATUSES:
        view.memory_curation_polling = False
        return
    if view.memory_curation_polls >= CURATION_MAX_POLLS:
        view.memory_curation_polling = False
        set_section_notice(view, 'memory', resolve('workspace.memory.curation_still_running', locale), 'info')
        return
    query = getattr(container, 'get_memory_curation_status_query', None)
    if query is None:
        view.memory_curation_polling = False
        return
    view.memory_curation_polls += 1
    try:
        result = await query.execute(user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - тихий опрос не должен ломать раздел
        view.memory_curation_poll_errors += 1
        _log.warning(
            'workspace: статус актуализации памяти не обновлён',
            extra={'user_id': user_id, 'action': 'poll_curation', 'error_type': type(exc).__name__},
        )
        if view.memory_curation_poll_errors >= CURATION_MAX_POLL_ERRORS:
            view.memory_curation_polling = False
            set_section_notice(view, 'memory', resolve('workspace.memory.curation_status_unavailable', locale), 'error')
        return
    view.memory_curation_poll_errors = 0
    previous = view.memory_curation_status
    status = _apply_curation_result(view, result, locale=locale, clear_when_empty=True)
    if previous not in _ACTIVE_CURATION_STATUSES or status not in _TERMINAL_CURATION_STATUSES:
        return
    await _announce_curation_terminal(view, status, locale=locale, user_id=user_id)
    await load_overview(view, container, user_id=user_id, keep_notice=True)
    if view.memory_history_loaded:
        await load_history(view, container, user_id=user_id)


async def _announce_curation_terminal(
    view: MemoryStateView,
    status: str,
    *,
    locale: str,
    user_id: str,
) -> None:
    """Показать честный терминальный исход куратора и записать его в лог."""
    job_id = view.memory_curation_job_id or None
    if status == 'completed':
        set_section_notice(view, 'memory', resolve('workspace.memory.curation_completed', locale), 'success')
        _log.info(
            'workspace: память актуализирована',
            extra={'user_id': user_id, 'action': 'curation_result', 'status': status, 'job_id': job_id},
        )
    elif status == 'no_changes':
        set_section_notice(view, 'memory', resolve('workspace.memory.curation_no_changes', locale), 'info')
        _log.info(
            'workspace: актуализация памяти без изменений',
            extra={'user_id': user_id, 'action': 'curation_result', 'status': status, 'job_id': job_id},
        )
    elif status == 'discarded':
        set_section_notice(view, 'memory', resolve('workspace.memory.curation_discarded', locale), 'info')
        _log.warning(
            'workspace: задача актуализации памяти устарела',
            extra={'user_id': user_id, 'action': 'curation_result', 'status': status, 'job_id': job_id},
        )
    elif status == 'failed':
        set_section_notice(view, 'memory', memory_curation_error(view.memory_curation_error_code, locale), 'error')
        _log.warning(
            'workspace: актуализация памяти завершилась ошибкой',
            extra={
                'user_id': user_id,
                'action': 'curation_result',
                'status': status,
                'job_id': job_id,
                'error_code': view.memory_curation_error_code or None,
            },
        )


async def forget_all(view: MemoryStateView, container: AppContainer | Any, *, user_id: str) -> None:
    """Очистить всю память владельца после подтверждения диалогом."""
    locale = locale_of(view)
    try:
        result = await _facade(container).forget_all(user_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: операция с памятью не выполнена',
            extra={'user_id': user_id, 'action': 'forget_all', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'memory', memory_form_error(exc, locale), 'error')
        return
    content_cleaned = bool(getattr(result, 'content_cleaned', True))
    if content_cleaned:
        set_section_notice(view, 'memory', resolve('workspace.memory.notice_cleared', locale), 'success')
        _log.info(
            'workspace: память пользователя очищена',
            extra={'user_id': user_id, 'action': 'forget_all', 'content_cleaned': True},
        )
    else:
        set_section_notice(view, 'memory', resolve('workspace.memory.notice_cleared_partial', locale), 'error')
        _log.warning(
            'workspace: память очищена частично',
            extra={'user_id': user_id, 'action': 'forget_all', 'content_cleaned': False},
        )
    _clear_file_editor(view)
    view.memory_history = []
    view.memory_history_loaded = True
    view.memory_selected_revision = 0
    view.memory_diff = []
    view.memory_diff_can_restore = False
    view.memory_inbox = []
    view.memory_inbox_count = 0
    view.memory_inbox_loaded = True
    view.memory_curation_status = ''
    view.memory_curation_job_id = ''
    view.memory_curation_error_code = ''
    view.memory_curation_polling = False
    view.memory_curation_polls = 0
    view.memory_curation_poll_errors = 0
    await load_overview(view, container, user_id=user_id, keep_notice=True)
