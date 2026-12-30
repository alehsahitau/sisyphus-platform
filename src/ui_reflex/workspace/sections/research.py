"""Фоновые исследовательские задачи: read-модель, создание, отмена и результат.

Функции раздела не импортируют компоненты и состояние Reflex: они получают
`state` и контейнер прикладных сценариев, поэтому правила экрана проверяются
без поднятия рантайма. Скрытые `run_id`/`conversation_id` наружу не попадают.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Protocol

from src.application.runs.turn import MAX_TURN_PROMPT_CHARS
from src.ui_reflex.i18n import format_short_datetime, resolve, translate_error
from src.ui_reflex.i18n.catalog import KEYS
from src.ui_reflex.i18n.errors import error_key
from src.ui_reflex.projection.workspace import iso_moment_value
from src.ui_reflex.workspace.sections._common import locale_of, set_section_notice

if TYPE_CHECKING:
    from src.bootstrap import AppContainer

__all__ = [
    'RESEARCH_LIST_LIMIT',
    'RESEARCH_QUESTION_MAX_CHARS',
    'RESEARCH_TITLE_MAX_CHARS',
    'ResearchStateView',
    'cancel_research',
    'load_research',
    'load_result',
    'start_research',
    'today_research',
]

_log = logging.getLogger(__name__)

#: Страница списка задач: тот же предел, что у целей и истории.
RESEARCH_LIST_LIMIT = 50

#: Предел названия карточки: сервер ограничивает только непустоту, UI не даёт
#: ввести бесконечную строку и проверяет тот же предел до отправки.
RESEARCH_TITLE_MAX_CHARS = 120

#: Вопрос уходит в обычный ход, поэтому предел совпадает с `AcceptTurnUseCase`.
RESEARCH_QUESTION_MAX_CHARS = MAX_TURN_PROMPT_CHARS

#: Длина фрагмента вопроса в карточке списка.
QUESTION_EXCERPT_CHARS = 240

_STATUS_TONES: dict[str, str] = {
    'queued': 'neutral',
    'running': 'accent',
    'completed': 'success',
    'failed': 'danger',
    'cancelled': 'neutral',
    'degraded': 'warning',
}

_CANCELLABLE_STATUSES = frozenset({'queued', 'running'})
_RESULT_STATUSES = frozenset({'completed', 'degraded'})
_TODAY_LIMIT = 5


async def today_research(container: AppContainer, *, user_id: str, locale: str) -> list[dict[str, str]] | None:
    """Последние известные статусы без скрытых id и вопросов. None означает отказ чтения."""
    try:
        async with asyncio.timeout(2):
            tasks = await container.list_research_tasks_query.overview(user_id=user_id, limit=RESEARCH_LIST_LIMIT)
    except Exception as exc:  # noqa: BLE001 - отказ фоновой панели не блокирует основной экран
        _log.warning('workspace: сводка исследований не прочитана', extra={'error_type': type(exc).__name__})
        return None
    prioritized = sorted(tasks, key=lambda task: _status_value(task.status) not in _CANCELLABLE_STATUSES)
    return [
        {
            'title': str(task.title)[:RESEARCH_TITLE_MAX_CHARS],
            'status_label': _status_label(task.status, locale),
            'status_tone': _STATUS_TONES.get(_status_value(task.status), 'neutral'),
        }
        for task in prioritized[:_TODAY_LIMIT]
    ]


class ResearchStateView(Protocol):
    """Поля `ResearchTasksState`, которые обновляют загрузки и действия."""

    locale: str
    research_tasks: list[dict[str, str]]
    research_loading: bool
    research_load_failed: bool
    research_title: str
    research_question: str
    research_notice: str
    research_notice_kind: str
    result_open: bool
    result_task_id: str
    result_title: str
    result_question: str
    result_text: str
    result_error: str


def _flag(value: bool) -> str:
    """Флаг действия строкой: состояние хранит только JSON-примитивы."""
    return 'true' if value else 'false'


def _status_value(status: Any) -> str:
    """Текстовое значение статуса без доменного перечисления в состоянии."""
    return str(getattr(status, 'value', status) or '')


def _status_label(status: Any, locale: str) -> str:
    """Локализованная подпись статуса; неизвестное значение не показывается сырым."""
    value = _status_value(status)
    key = f'research.status.{value}'
    if key in KEYS:
        return resolve(key, locale)
    return resolve('research.status.unknown', locale)


def _reason_label(code: str, locale: str) -> str:
    """Локализованная причина отказа или деградации по машинному коду."""
    value = str(code or '').strip()
    if not value:
        return ''
    for key in (f'research.reason.{value}', error_key(value), f'chat.degraded.{value}'):
        if key in KEYS:
            return resolve(key, locale)
    return resolve('research.reason.other', locale)


def _error_text(exc: Exception, locale: str, fallback_key: str) -> str:
    """Безопасный текст отказа действия; серверное сообщение не выводится."""
    code = str(getattr(exc, 'code', '') or '').strip()
    details = getattr(exc, 'details', {}) or {}
    if code == 'invalid_command' and isinstance(details, dict) and details.get('reason') == 'text_too_long':
        return resolve('research.error_question_too_long', locale, limit=RESEARCH_QUESTION_MAX_CHARS)
    if code and error_key(code) in KEYS:
        return translate_error(code, locale)
    return resolve(fallback_key, locale)


def _excerpt(question: str, limit: int = QUESTION_EXCERPT_CHARS) -> str:
    """Однострочный фрагмент вопроса для карточки списка."""
    text = ' '.join(str(question or '').split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + '…'


def _view(task: Any, locale: str) -> dict[str, str]:
    """Собрать строку списка задач из `ResearchTaskView` без скрытых ссылок."""
    title = str(task.title or '')
    question = str(task.question or '')
    status_value = _status_value(task.status)
    return {
        'research_task_id': str(task.research_task_id or ''),
        'title': title,
        'question': question,
        'question_excerpt': _excerpt(question),
        'status': status_value,
        'status_label': _status_label(task.status, locale),
        'status_tone': _STATUS_TONES.get(status_value, 'neutral'),
        'error_label': _reason_label(str(task.error_code or ''), locale),
        'created_at': format_short_datetime(task.created_at, locale),
        'created_at_iso': iso_moment_value(task.created_at),
        'updated_at': format_short_datetime(task.updated_at, locale),
        'updated_at_iso': iso_moment_value(task.updated_at),
        'can_cancel': _flag(status_value in _CANCELLABLE_STATUSES),
        'can_open_result': _flag(status_value in _RESULT_STATUSES),
        'cancel_aria': resolve('research.cancel_aria', locale, title=title),
        'open_result_aria': resolve('research.open_result_aria', locale, title=title),
    }


async def load_research(
    state: ResearchStateView,
    container: AppContainer,
    *,
    user_id: str,
    quiet: bool = False,
    keep_notice: bool = False,
) -> None:
    """Прочитать список задач владельца, сначала сверив их с запусками.

    `quiet` — фоновый опрос: временный сбой не стирает показанный список и не
    подменяет сообщение действия ошибкой загрузки. `keep_notice` сохраняет
    сообщение только что выполненного действия даже после прошлой ошибки.
    """
    locale = locale_of(state)
    was_failed = state.research_load_failed
    state.research_loading = True
    state.research_load_failed = False
    try:
        await container.reconcile_user_research_tasks_use_case.execute(user_id=user_id)
        tasks = await container.list_research_tasks_query.execute(user_id=user_id, limit=RESEARCH_LIST_LIMIT)
    except Exception as exc:  # noqa: BLE001 - ошибка списка не ломает остальные разделы
        _log.warning(
            'workspace: исследовательские задачи не прочитаны',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
        state.research_loading = False
        if quiet:
            state.research_load_failed = was_failed
            return
        state.research_tasks = []
        state.research_load_failed = True
        set_section_notice(state, 'research', resolve('research.error_load', locale), 'error')
        return
    state.research_tasks = [_view(task, locale) for task in tasks]
    state.research_loading = False
    state.research_load_failed = False
    if was_failed and not keep_notice and state.research_notice_kind == 'error':
        set_section_notice(state, 'research', '', 'info')


async def start_research(
    state: ResearchStateView,
    container: AppContainer,
    *,
    user_id: str,
    title: str,
    question: str,
) -> None:
    """Создать задачу и принять её durable-запуск; форму очищать только при успехе."""
    locale = locale_of(state)
    try:
        await container.start_research_task_use_case.execute(user_id=user_id, title=title, question=question)
    except Exception as exc:  # noqa: BLE001 - отказ сценария показывается текстом
        _log.warning(
            'workspace: исследовательская задача не создана',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
        set_section_notice(state, 'research', _error_text(exc, locale, 'research.error_start'), 'error')
        return
    state.research_title = ''
    state.research_question = ''
    set_section_notice(state, 'research', resolve('research.started', locale), 'success')


async def cancel_research(
    state: ResearchStateView,
    container: AppContainer,
    *,
    user_id: str,
    research_task_id: str,
) -> None:
    """Отменить задачу владельца; кооперативная отмена может ещё идти."""
    locale = locale_of(state)
    try:
        task = await container.cancel_research_task_use_case.execute(
            user_id=user_id,
            research_task_id=research_task_id,
        )
    except Exception as exc:  # noqa: BLE001 - отказ сценария показывается текстом
        _log.warning(
            'workspace: исследовательская задача не отменена',
            extra={
                'user_id': user_id,
                'research_task_id': research_task_id,
                'error_type': type(exc).__name__,
            },
        )
        set_section_notice(state, 'research', _error_text(exc, locale, 'research.error_cancel'), 'error')
        return
    if _status_value(task.status) == 'cancelled':
        set_section_notice(state, 'research', resolve('research.cancelled', locale), 'success')
    else:
        set_section_notice(state, 'research', resolve('research.cancel_requested', locale), 'success')


def _still_open(state: ResearchStateView, research_task_id: str) -> bool:
    """Результат запоздавшего запроса не перезаписывает закрытый или чужой диалог."""
    return bool(state.result_open and state.result_task_id == research_task_id)


async def load_result(
    state: ResearchStateView,
    container: AppContainer,
    *,
    user_id: str,
    research_task_id: str,
) -> None:
    """Загрузить итоговый ответ задачи для открытого read-only диалога."""
    locale = locale_of(state)
    try:
        await container.reconcile_user_research_tasks_use_case.execute(user_id=user_id)
        task = await container.get_research_task_query.execute(user_id=user_id, research_task_id=research_task_id)
        result = await container.get_research_task_result_query.execute(
            user_id=user_id,
            research_task_id=research_task_id,
        )
    except Exception as exc:  # noqa: BLE001 - отказ показывается внутри диалога
        _log.warning(
            'workspace: результат исследования не прочитан',
            extra={
                'user_id': user_id,
                'research_task_id': research_task_id,
                'error_type': type(exc).__name__,
            },
        )
        if _still_open(state, research_task_id):
            state.result_error = _error_text(exc, locale, 'research.error_result')
        return
    if not _still_open(state, research_task_id):
        return
    state.result_title = str(task.title or state.result_title)
    state.result_question = str(task.question or state.result_question)
    content = str(result or '').strip()
    if not content:
        state.result_text = ''
        state.result_error = resolve('research.result_missing', locale)
        return
    state.result_text = content
    state.result_error = ''
