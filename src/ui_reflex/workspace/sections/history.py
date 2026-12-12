"""Read-модели истории workspace: очередь, запуски, решения и разговоры.

Здесь же — общая политика окон «Показать ещё»: потолок чтения и шаг расширения
одинаковы для всех списков раздела, поэтому границы живут в одном месте.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Protocol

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
    awaiting = [run for run in runs if run.status is RunStatus.AWAITING_DECISION]
    plans = await asyncio.gather(
        *(container.get_run_resume_plan_query.execute(run_id=run.run_id, actor_user_id=user_id) for run in awaiting),
        return_exceptions=True,
    )
    needs_resume: dict[str, bool] = {}
    for run, plan in zip(awaiting, plans, strict=True):
        if isinstance(plan, BaseException):
            # Флаг продолжения не должен ломать историю: причина — в лог.
            _log.warning(
                'workspace: план продолжения не проверен',
                extra={'user_id': user_id, 'error_type': type(plan).__name__, 'run_id': run.run_id},
            )
            needs_resume[run.run_id] = False
            continue
        needs_resume[run.run_id] = plan is not None
    titles = {item['conversation_id']: item['title'] for item in view.conversations}
    if not titles:
        try:
            records = await container.list_conversations_query.execute(
                user_id=user_id,
                limit=view.conversations_limit,
            )
        except Exception as exc:  # noqa: BLE001 - заголовок не должен ломать историю
            _log.warning(
                'workspace: заголовки разговоров не прочитаны',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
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
    """Прочитать историю решений владельца."""
    try:
        proposals = await container.list_proposal_history_query.execute(user_id=user_id, limit=limit)
    except Exception as exc:  # noqa: BLE001 - история не должна ломать workspace
        _log.warning(
            'workspace: история решений не прочитана',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
        view.decisions = []
        return
    view.decisions = [decision_history_view(item, locale=view.locale) for item in proposals]
