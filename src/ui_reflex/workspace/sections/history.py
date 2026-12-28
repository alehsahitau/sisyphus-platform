"""Read-модели истории workspace: очередь, запуски, решения и разговоры.

Здесь же — общая политика окон «Показать ещё»: потолок чтения и шаг расширения
одинаковы для всех списков раздела, поэтому границы живут в одном месте.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Protocol

from src.application.conversations.queries import MAX_CONVERSATION_PAGE
from src.application.events import RunStatus
from src.application.runs.queries import MAX_WORKSPACE_PAGE
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n import format_short_datetime, resolve
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE
from src.ui_reflex.projection import decision_history_view, iso_moment_value, proposal_queue_view, run_view
from src.ui_reflex.workspace.derivations import fold_text

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.dto import ConversationRecord
    from src.bootstrap import AppContainer

__all__ = [
    'CONVERSATIONS_WINDOW_MAX',
    'HISTORY_MAX',
    'PAGE_STEP',
    'RUNS_WINDOW_MAX',
    'HistoryStateView',
    'extend_conversations',
    'extend_runs',
    'has_more_conversations',
    'has_more_runs',
    'load_conversations',
    'load_decisions',
    'load_pending',
    'load_runs',
    'window_label',
]

_log = get_logger(__name__)

#: Шаг «Показать ещё» и верхняя граница одного чтения (политика запросов).
PAGE_STEP = 50
HISTORY_MAX = 200

#: Потолок окна: продуктовый лимит не должен превышать границу запроса.
RUNS_WINDOW_MAX = min(HISTORY_MAX, MAX_WORKSPACE_PAGE)
CONVERSATIONS_WINDOW_MAX = min(HISTORY_MAX, MAX_CONVERSATION_PAGE)


def window_label(count: int, locale: str = DEFAULT_LOCALE) -> str:
    """Подпись окна: явно показывает, что список ограничен окном, а не «весь»."""
    return resolve('common.window_last', locale, count=count)


def search_label(count: int, locale: str = DEFAULT_LOCALE) -> str:
    """Подпись результата поиска: сколько найдено в загруженном окне."""
    return resolve('common.search_found', locale, count=count)


def has_more_runs(limit: int) -> bool:
    """Есть ли смысл запросить более старые запуски."""
    return limit < RUNS_WINDOW_MAX


def extend_runs(has_more: bool, limit: int, max_step: int) -> int:
    """Следующий лимит окна запусков; `max_step` — потолок чтения."""
    if not has_more:
        return limit
    return min(limit + PAGE_STEP, max_step)


def has_more_conversations(limit: int) -> bool:
    """Есть ли смысл запросить более старые разговоры."""
    return limit < CONVERSATIONS_WINDOW_MAX


def extend_conversations(has_more: bool, limit: int, max_step: int) -> int:
    """Следующий лимит окна разговоров; `max_step` — потолок чтения."""
    if not has_more:
        return limit
    return min(limit + PAGE_STEP, max_step)


class HistoryStateView(Protocol):
    """Поля истории, которые обновляют загрузки."""

    pending: list[dict[str, str]]
    runs: list[dict[str, str]]
    decisions: list[dict[str, str]]
    conversations: list[dict[str, str]]
    runs_limit: int
    conversations_limit: int
    locale: str
    approval_reject_id: str
    approval_reject_comment: str
    approval_reject_error: str


async def load_pending(
    view: HistoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    limit: int,
    notify: Callable[[str, str], None],
) -> None:
    """Прочитать очередь решений владельца; сбой не ломает остальные панели."""
    try:
        proposals = await container.list_pending_proposals_query.execute(user_id=user_id, limit=limit)
    except Exception as exc:  # noqa: BLE001 - одна панель не должна ломать workspace
        _log.warning(
            'workspace: очередь решений не прочитана',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
        notify(resolve('workspace.history.notice_pending_failed', view.locale), 'error')
        view.pending = []
        return
    view.pending = [proposal_queue_view(proposal, locale=view.locale) for proposal in proposals]
    active_ids = {item['proposal_id'] for item in view.pending}
    if view.approval_reject_id and view.approval_reject_id not in active_ids:
        view.approval_reject_id = ''
        view.approval_reject_comment = ''
        view.approval_reject_error = ''


async def load_runs(
    view: HistoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    notify: Callable[[str, str], None],
) -> None:
    """Прочитать историю запусков и отметить, где нужно продолжение HITL."""
    try:
        runs = await container.list_runs_query.execute(user_id=user_id, limit=view.runs_limit)
    except Exception as exc:  # noqa: BLE001 - история не должна ломать остальные блоки
        _log.warning(
            'workspace: история запусков не прочитана',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
        notify(resolve('workspace.history.notice_runs_failed', view.locale), 'error')
        view.runs = []
        return
    if not runs:
        # Пустая история не нуждается ни в планах, ни в заголовках разговоров:
        # два лишних запроса на каждом открытии раздела у нового пользователя.
        view.runs = []
        return
    awaiting = [run for run in runs if run.status is RunStatus.AWAITING_DECISION]
    awaiting_ids = [run.run_id for run in awaiting]
    titles = {item['conversation_id']: item['title'] for item in view.conversations}
    title_query: Any = None
    if not titles:
        title_query = container.list_conversations_query.execute(
            user_id=user_id,
            limit=view.conversations_limit,
        )
    plan_query: Any = (
        container.get_run_resume_plan_query.execute_many(run_ids=awaiting_ids, actor_user_id=user_id)
        if awaiting_ids
        else None
    )
    # Пакет планов и запасные заголовки независимы: два запроса вместо N+1.
    results = await asyncio.gather(
        *([plan_query] if plan_query is not None else []),
        *([title_query] if title_query is not None else []),
        return_exceptions=True,
    )
    needs_resume: dict[str, bool] = {}
    result_index = 0
    if plan_query is not None:
        plans = results[result_index]
        result_index += 1
        if isinstance(plans, BaseException):
            _log.warning(
                'workspace: планы продолжения не проверены',
                extra={'user_id': user_id, 'error_type': type(plans).__name__},
            )
        else:
            plans_by_run = plans if isinstance(plans, dict) else {}
            for run_id in awaiting_ids:
                needs_resume[run_id] = plans_by_run.get(run_id) is not None
    if title_query is not None:
        records = results[result_index]
        if isinstance(records, BaseException):
            _log.warning(
                'workspace: заголовки разговоров не прочитаны',
                extra={'user_id': user_id, 'error_type': type(records).__name__},
            )
        else:
            titles = {
                record.conversation_id: record.title or resolve('workspace.untitled', view.locale) for record in records
            }
    view.runs = [
        run_view(
            run,
            needs_resume=needs_resume.get(run.run_id, False),
            conversation_title=titles.get(run.conversation_id, ''),
            locale=view.locale,
        )
        for run in runs
    ]


def _conversation_view(item: ConversationRecord, locale: str) -> dict[str, str]:
    """Строка разговора с готовой датой и свёрнутым названием для поиска.

    `title_folded` — не второй источник истины, а нормализованный ключ: клиент
    фильтрует загруженное окно без повторного запроса и без второй копии списка
    в дельте.
    """
    title = item.title or resolve('workspace.untitled', locale)
    return {
        'conversation_id': item.conversation_id,
        'title': title,
        'title_folded': fold_text(title),
        'updated_at': format_short_datetime(item.updated_at, locale) if item.updated_at else '',
        'updated_at_iso': iso_moment_value(item.updated_at),
    }


async def load_conversations(
    view: HistoryStateView,
    container: AppContainer,
    *,
    user_id: str,
    notify: Callable[[str, str], None],
) -> None:
    """Прочитать список разговоров для раздела «История»."""
    try:
        records = await container.list_conversations_query.execute(
            user_id=user_id,
            limit=view.conversations_limit,
        )
    except Exception as exc:  # noqa: BLE001 - история не должна ломать остальные блоки
        _log.warning(
            'workspace: разговоры не прочитаны',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
        notify(resolve('workspace.history.notice_conversations_failed', view.locale), 'error')
        view.conversations = []
        return
    view.conversations = [_conversation_view(item, view.locale) for item in records]


async def load_decisions(view: HistoryStateView, container: AppContainer, *, user_id: str, limit: int) -> None:
    """Прочитать историю решений владельца вместе с записанными решениями."""
    try:
        entries = await container.list_decision_history_query.execute(user_id=user_id, limit=limit)
    except Exception as exc:  # noqa: BLE001 - история не должна ломать workspace
        _log.warning(
            'workspace: история решений не прочитана',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
        view.decisions = []
        return
    view.decisions = [
        decision_history_view(entry.proposal, decision=entry.decision, locale=view.locale) for entry in entries
    ]
