"""SmartSteerTriage в чате: загрузка карточек, решения владельца и переход в ветку.

UI остаётся тонким: действия вызывают прикладные сценарии и обновляют только
проекцию состояния. Карточка предложения не запускает ветку сама — только
явное действие владельца; чужие и неизвестные id единый отказ не раскрывает.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.errors import ApplicationError
from src.application.runs.steer_triage import (
    ResolveSteerProposalAction,
    ResolveSteerProposalCommand,
)
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n import format_short_datetime, resolve, translate_error
from src.ui_reflex.workspace.navigation import conversation_route

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = [
    'add_proposal',
    'load_steer_proposals',
    'proposal_fields',
    'resolve_proposal',
]

_log = get_logger(__name__)


def proposal_fields(view: Any, *, locale: str = 'ru') -> dict[str, str]:
    """Собрать JSON-примитивы карточки из `SteerBranchProposalView`."""
    created = getattr(view, 'created_at', None)
    created_label = format_short_datetime(created, locale) if created is not None else ''
    created_iso = ''
    if created is not None:
        created_iso = created.isoformat() if hasattr(created, 'isoformat') else str(created)
    return {
        'proposal_id': str(getattr(view, 'proposal_id', '') or ''),
        'preview': str(getattr(view, 'preview', '') or ''),
        'created_label': created_label,
        'created_at_iso': created_iso,
    }


def add_proposal(state: Any, view: Any, *, locale: str | None = None) -> None:
    """Добавить или заменить карточку предложения в начале списка."""
    fields = proposal_fields(view, locale=locale or str(getattr(state, 'locale', 'ru') or 'ru'))
    proposal_id = fields['proposal_id']
    if not proposal_id:
        return
    current = [item for item in getattr(state, 'steer_proposals', []) if item.get('proposal_id') != proposal_id]
    state.steer_proposals = [fields, *current]


def _remove_proposal(state: Any, proposal_id: str) -> None:
    """Убрать карточку предложения из локальной проекции."""
    state.steer_proposals = [
        item for item in getattr(state, 'steer_proposals', []) if item.get('proposal_id') != proposal_id
    ]


async def load_steer_proposals(state: Any, container: Any, *, user_id: str) -> None:
    """Перечитать pending-предложения активного запуска; сбой не ломает чат."""
    run_id = str(getattr(state, '_run_id', '') or '')
    conversation_id = str(getattr(state, '_conversation_id', '') or '')
    if not run_id or not conversation_id:
        state.steer_proposals = []
        return
    try:
        views = await container.list_steer_proposals_query.execute(
            user_id=user_id,
            conversation_id=conversation_id,
            run_id=run_id,
        )
    except ApplicationError as exc:
        _log.warning(
            'reflex: предложения ветки не прочитаны',
            extra={
                'user_id': user_id,
                'conversation_id': conversation_id,
                'run_id': run_id,
                'code': exc.code,
            },
        )
        state.steer_proposals = []
        return
    except Exception as exc:  # noqa: BLE001 - карточка не должна ронять чат
        _log.warning(
            'reflex: чтение предложений ветки сорвалось',
            extra={
                'user_id': user_id,
                'conversation_id': conversation_id,
                'run_id': run_id,
                'error_type': type(exc).__name__,
            },
        )
        state.steer_proposals = []
        return
    locale = str(getattr(state, 'locale', 'ru') or 'ru')
    state.steer_proposals = [proposal_fields(item, locale=locale) for item in views]


def _handle_failure(state: Any, *, user_id: str, target: str, exc: ApplicationError) -> None:
    """Показать безопасный отказ и убрать недоступную карточку."""
    _log.warning(
        'reflex: решение по предложению ветки отклонено',
        extra={
            'user_id': user_id,
            'proposal_id': target,
            'code': exc.code,
            'error_type': type(exc).__name__,
        },
    )
    if exc.code == 'not_found':
        _remove_proposal(state, target)
        state._notify(resolve('chat.notice.steer_not_found', state.locale), 'info')
        return
    if str((exc.details or {}).get('reason') or '') == 'steer_proposal_resolved':
        _remove_proposal(state, target)
        state._notify(resolve('chat.notice.steer_resolved', state.locale), 'info')
        return
    state._notify(translate_error(exc.code, state.locale, message=exc.message), 'error')


async def _finish_success(
    state: Any, target: str, action: ResolveSteerProposalAction, result: Any
) -> AsyncIterator[Any]:
    """Обновить проекцию и вернуть переход для успешного решения."""
    _remove_proposal(state, target)
    if action is ResolveSteerProposalAction.ACCEPT_BRANCH:
        state._notify(resolve('chat.notice.steer_branch_opened', state.locale), 'info')
        if result.conversation_id:
            yield rx.redirect(conversation_route(result.conversation_id), replace=True)
        return
    if action is ResolveSteerProposalAction.ENQUEUE_NOW:
        if result.queued is not None and not result.already_resolved:
            from src.ui_reflex.chat import outbox as chat_outbox  # noqa: PLC0415 - разрыв цикла outbox → steer_triage

            chat_outbox.apply_queued_message(state, result.queued, result.run_id or state._run_id)
        state._notify(resolve('chat.notice.queued', state.locale), 'info')
        return
    state._notify(resolve('chat.notice.steer_dismissed', state.locale), 'info')


async def resolve_proposal(state: Any, proposal_id: str, *, action: ResolveSteerProposalAction) -> AsyncIterator[Any]:
    """Выполнить явное действие владельца по карточке предложения."""
    target = str(proposal_id or '').strip()
    if not target or bool(getattr(state, 'steer_deciding', False)):
        return
    user_id = await state._principal()
    if user_id is None:
        state._notify(resolve('chat.notice.auth_required', state.locale), 'error')
        return
    state.steer_deciding = True
    try:
        # Промежуточный кадр «решаю»: без него дельты уходят клиенту только в
        # конце обработчика, и busy-кнопки/подпись не видны на медленном accept.
        yield
        result = await get_container().resolve_steer_proposal_use_case.execute(
            ResolveSteerProposalCommand(
                user_id=user_id,
                proposal_id=target,
                action=action,
                user_role=await state._principal_role(),
            )
        )
    except ApplicationError as exc:
        _handle_failure(state, user_id=user_id, target=target, exc=exc)
        return
    except Exception as exc:  # noqa: BLE001 - граница адаптера
        _log.error(
            'reflex: решение по предложению ветки не выполнено',
            extra={
                'user_id': user_id,
                'proposal_id': target,
                'error_type': type(exc).__name__,
            },
            exc_info=True,
        )
        state._notify(resolve('chat.notice.send_failed', state.locale), 'error')
        return
    finally:
        state.steer_deciding = False
    async for event in _finish_success(state, target, action, result):
        yield event


def get_container() -> Any:
    """Вернуть контейнер приложения через ленивый импорт (тесты подменяют модуль)."""
    from src.bootstrap import get_app_container  # noqa: PLC0415 - разрыв цикла bootstrap ↔ ui_reflex

    return get_app_container()
