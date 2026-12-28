"""HITL-решения и безопасный повтор resume без Reflex-событий.

Функции выполняют прикладной сценарий и возвращают `conversation_id`, который
UI должен открыть. Сами `yield`-события остаются в `WorkspaceState`: это
контракт Reflex, а не бизнес-логика.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from src.application.approvals.dto import approval_status_text
from src.application.approvals.resume_run import ResumeCommand
from src.application.events import RunStatus
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import resolve
from src.ui_reflex.workspace.sections._common import locale_of
from src.ui_reflex.workspace.sections.errors import decision_error

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.bootstrap import AppContainer

__all__ = ['ApprovalsStateView', 'decide', 'resume_run', 'retry_resume']

_log = get_logger(__name__)


class ApprovalsStateView(Protocol):
    """Поля состояния, нужные решениям HITL."""

    notice: str
    notice_kind: str
    section: str
    locale: str


async def resume_run(
    container: AppContainer,
    *,
    user_id: str,
    run_id: str,
    decisions: tuple[dict[str, str], ...],
) -> None:
    """Передать durable-решения worker'у как `Command(resume=...)`.

    Секреты не передаются: непрозрачные ссылки уже лежат во входе запуска.
    Ошибки не перехватываются: решение уже записано, а текст для пользователя
    зависит от экрана, поэтому его формирует вызывающий.
    """
    async for _envelope in container.resume_run_use_case.execute(
        ResumeCommand(
            actor_user_id=user_id,
            run_id=run_id,
            decisions=decisions,
        )
    ):
        pass


async def decide(
    view: ApprovalsStateView,
    container: AppContainer,
    *,
    user_id: str,
    proposal_id: str,
    decision: str,
    comment: str = '',
    after: Callable[[], Awaitable[None]],
    on_error: Callable[[Exception], None] | None = None,
) -> str | None:
    """Применить решение и, если нужно, продолжить запуск через worker.

    Возвращает `conversation_id` для открытия чата; `None` — решение не
    применено (отказ уже показан в `notice`). Решение остаётся durable при
    любом исходе resume, поэтому разговор открывается и тогда, когда batch ещё
    ждёт остальных решений или продолжение отклонено: карточки и причина
    остаются на экране чата, а не на странице, откуда кликнули.

    `comment` — необязательная причина отказа; текст причины не логируется.
    `on_error` получает исходное исключение до его перевода в текст: экрану,
    который обязан погасить действия (конфликт версий), нужен машинный код, а
    не формулировка для пользователя.
    """
    try:
        result = await container.resolve_approval_use_case.execute(
            actor_user_id=user_id,
            proposal_id=proposal_id,
            decision=decision,
            comment=comment,
        )
    except Exception as exc:  # noqa: BLE001 - граница адаптера: показать причину
        _log.error(
            'workspace: решение HITL не применено',
            extra={
                'user_id': user_id,
                'error_type': type(exc).__name__,
                'proposal_id': proposal_id,
                'has_comment': bool(comment),
            },
            exc_info=True,
        )
        view.notice = decision_error(exc, locale_of(view))
        view.notice_kind = 'error'
        if on_error is not None:
            on_error(exc)
        await after()
        return None

    view.notice_kind = 'info'
    view.notice = approval_status_text(
        str(getattr(result, 'status_message', '') or ''),
        getattr(result, 'status_params', None),
        pending=not result.resume_decisions,
        locale=locale_of(view),
    )
    await after()
    view.section = 'chat'
    conversation_id = result.proposal.conversation_id
    if not result.resume_decisions:
        return conversation_id
    status = await container.get_runtime_status_query.execute()
    if status.execution_mode != 'worker':
        # UI не исполняет граф: в inprocess-режиме длинный resume заблокировал
        # бы event-loop, поэтому продолжение должно идти через worker.
        view.notice = resolve('workspace.approvals.notice_worker_required', locale_of(view))
        return conversation_id

    try:
        await resume_run(
            container,
            user_id=user_id,
            run_id=result.proposal.run_id,
            decisions=result.resume_decisions,
        )
    except Exception as exc:  # noqa: BLE001 - граница адаптера: решение уже durable
        _log.error(
            'workspace: resume запуска не выполнен',
            extra={
                'user_id': user_id,
                'error_type': type(exc).__name__,
                'run_id': result.proposal.run_id,
            },
            exc_info=True,
        )
        view.notice = resolve('workspace.approvals.notice_resume_failed', locale_of(view))
        view.notice_kind = 'error'
        return conversation_id

    return conversation_id


async def retry_resume(
    view: ApprovalsStateView,
    container: AppContainer,
    *,
    user_id: str,
    run_id: str,
    reload_pending: Callable[[], Awaitable[None]],
    reload_runs: Callable[[], Awaitable[None]],
) -> str | None:
    """Повторить безопасное продолжение после сбоя resume.

    План строится только если все решения последнего batch'а уже durable;
    повторное применение правок не выполняется. Возвращает `conversation_id`
    для открытия чата либо `None`, если продолжение не запущено.
    """
    try:
        plan = await container.get_run_resume_plan_query.execute(
            run_id=run_id,
            actor_user_id=user_id,
        )
    except Exception as exc:  # noqa: BLE001 - граница адаптера
        _log.warning(
            'workspace: план продолжения не построен',
            extra={'error_type': type(exc).__name__, 'run_id': run_id},
        )
        view.notice = decision_error(exc, locale_of(view))
        await reload_pending()
        await reload_runs()
        return None
    if plan is None:
        view.notice = resolve('workspace.approvals.notice_resume_pending', locale_of(view))
        await reload_pending()
        await reload_runs()
        return None
    status = await container.get_runtime_status_query.execute()
    if status.execution_mode != 'worker':
        view.notice = resolve('workspace.approvals.notice_worker_required', locale_of(view))
        return None
    try:
        await resume_run(
            container,
            user_id=user_id,
            run_id=plan.run_id,
            decisions=plan.decisions,
        )
    except Exception as exc:  # noqa: BLE001 - решение уже durable, run мог уйти вперёд
        try:
            snapshot = await container.get_run_snapshot_query.execute(
                run_id=plan.run_id,
                actor_user_id=user_id,
                limit=1,
            )
        except Exception:  # noqa: BLE001 - диагностика не должна скрывать исход resume
            snapshot = None
        if snapshot is not None and snapshot.run.status is not RunStatus.AWAITING_DECISION:
            view.notice = resolve('workspace.approvals.notice_resume_already', locale_of(view))
            view.section = 'chat'
            return plan.conversation_id
        _log.warning(
            'workspace: повторный resume не выполнен',
            extra={'error_type': type(exc).__name__, 'run_id': plan.run_id},
        )
        view.notice = resolve('workspace.approvals.notice_resume_refused', locale_of(view))
        await reload_pending()
        await reload_runs()
        return None
    view.notice = resolve('workspace.approvals.notice_resume_started', locale_of(view))
    view.section = 'chat'
    return plan.conversation_id
