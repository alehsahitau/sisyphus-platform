"""Цели в рабочей области: список, создание, запуск и решение.

Экран читает только прикладные запросы и сценарии. Новый разговор для цели
создаётся здесь же: приём хода разрешает ещё не сохранённый разговор, а история
создаётся на первом сообщении.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src.application.goals.dto import CreateGoalCommand, GoalView
from src.application.runs.lifecycle import CancelRunCommand
from src.ui_reflex.i18n import resolve, translate_error

if TYPE_CHECKING:
    from src.bootstrap.container import AppContainer

__all__ = ['create_goal', 'decide_goal', 'load_goals', 'start_goal', 'stop_goal']

_log = logging.getLogger(__name__)

#: Агент цели по умолчанию: подготовка результата — сценарий базового агента.
DEFAULT_GOAL_AGENT = 'assistant'


def _flag(value: bool) -> str:
    """Флаг действия в строке списка: состояние хранит только JSON-примитивы."""
    return 'true' if value else 'false'


def _reason_label(reason: str, locale: str) -> str:
    """Подпись причины по каталогу; неизвестный код не показываем сырым."""
    reason = str(reason or '').strip()
    if not reason:
        return ''
    try:
        return resolve(f'goals.reason.{reason}', locale)
    except KeyError:
        return resolve('goals.reason.other', locale)


def _view(goal: Any, locale: str) -> dict[str, str]:
    """Строка списка целей без доменного объекта в state."""
    view = GoalView.from_goal(goal)
    return {
        'goal_id': view.goal_id,
        'title': view.title,
        'contract': view.result_contract,
        'status_label': resolve(f'goals.status.{view.status.value}', locale),
        'status_key': view.status.value,
        'blocking_reason': _reason_label(view.blocking_reason, locale),
        'can_start': _flag(view.can_start),
        'can_decide': _flag(view.can_decide),
        'can_cancel': _flag(view.can_cancel),
    }


async def load_goals(state: Any, container: AppContainer, *, user_id: str) -> None:
    """Прочитать список целей владельца."""
    state.goals_loading = True
    try:
        # Сначала сверяем running-цели с фактическими запусками: карточка не должна
        # показывать «выполняется», если запуск уже завершился или исчез.
        await container.reconcile_user_goals_use_case.execute(user_id=user_id)
        goals = await container.list_goals_query.execute(user_id=user_id, limit=50)
    except Exception as exc:  # noqa: BLE001 - ошибка списка не ломает остальные разделы
        _log.warning('workspace: цели не прочитаны', extra={'error_type': type(exc).__name__})
        state.goals_loading = False
        state.goal_notice = resolve('goals.error_load', state.locale)
        state.goal_notice_kind = 'error'
        return
    state.goals = [_view(goal, state.locale) for goal in goals]
    state.goals_loading = False


async def create_goal(state: Any, container: AppContainer, *, user_id: str) -> bool:
    """Создать карточку цели из формы; вернуть успех для очистки полей."""
    title = str(state.goal_title or '').strip()
    contract = str(state.goal_contract or '').strip()
    if not title or not contract:
        state.goal_notice = resolve('goals.error_required', state.locale)
        state.goal_notice_kind = 'error'
        return False
    try:
        await container.goal_service.create(
            CreateGoalCommand(
                user_id=user_id,
                conversation_id=uuid4().hex,
                agent_id=DEFAULT_GOAL_AGENT,
                title=title,
                result_contract=contract,
                steps=tuple(line.strip() for line in str(state.goal_steps or '').splitlines() if line.strip()),
            )
        )
    except Exception as exc:  # noqa: BLE001 - отказ сценария показывается текстом
        _log.warning('workspace: цель не создана', extra={'error_type': type(exc).__name__})
        state.goal_notice = resolve('goals.error_create', state.locale)
        state.goal_notice_kind = 'error'
        return False
    state.goal_title = ''
    state.goal_contract = ''
    state.goal_steps = ''
    state.goal_notice = resolve('goals.created', state.locale)
    state.goal_notice_kind = 'success'
    return True


async def start_goal(
    state: Any,
    container: AppContainer,
    *,
    user_id: str,
    user_role: str,
    goal_id: str,
) -> None:
    """Выпустить дочерний запуск цели."""
    try:
        await container.start_goal_use_case.execute(
            user_id=user_id,
            user_role=user_role,
            goal_id=goal_id,
        )
    except Exception as exc:  # noqa: BLE001 - отказ показывается текстом
        _log.warning(
            'workspace: цель не запущена',
            extra={'goal_id': goal_id, 'error_type': type(exc).__name__},
        )
        state.goal_notice_kind = 'error'
        state.goal_notice = _goal_error(state, exc)
    else:
        state.goal_notice_kind = 'success'
        state.goal_notice = resolve('goals.started', state.locale)


async def decide_goal(
    state: Any,
    container: AppContainer,
    *,
    user_id: str,
    goal_id: str,
    accept: bool,
    reason: str = '',
) -> None:
    """Принять или отклонить результат цели."""
    try:
        if accept:
            await container.goal_service.accept(user_id=user_id, goal_id=goal_id)
            state.goal_notice = resolve('goals.accepted', state.locale)
        else:
            await container.goal_service.reject(user_id=user_id, goal_id=goal_id, reason=reason)
            state.goal_notice = resolve('goals.rejected', state.locale)
        state.goal_notice_kind = 'success'
    except Exception as exc:  # noqa: BLE001 - отказ показывается текстом
        _log.warning(
            'workspace: решение по цели не сохранено',
            extra={'goal_id': goal_id, 'error_type': type(exc).__name__},
        )
        state.goal_notice_kind = 'error'
        state.goal_notice = _goal_error(state, exc)


async def stop_goal(state: Any, container: AppContainer, *, user_id: str, goal_id: str) -> None:
    """Отменить цель и, если запуск ещё жив, остановить его."""
    try:
        goal = await container.get_goal_query.execute(user_id=user_id, goal_id=goal_id)
        await container.goal_service.cancel(user_id=user_id, goal_id=goal_id)
        if str(goal.status.value) == 'running':
            active = await container.get_active_run_query.execute(
                conversation_id=goal.conversation_id,
                actor_user_id=user_id,
            )
            if active is not None:
                await container.cancel_run_use_case.execute(
                    CancelRunCommand(actor_user_id=user_id, run_id=active.run.run_id)
                )
        state.goal_notice = resolve('goals.cancelled', state.locale)
        state.goal_notice_kind = 'success'
    except Exception as exc:  # noqa: BLE001 - отказ показывается текстом
        _log.warning(
            'workspace: цель не отменена',
            extra={'goal_id': goal_id, 'error_type': type(exc).__name__},
        )
        state.goal_notice_kind = 'error'
        state.goal_notice = _goal_error(state, exc)


def _goal_error(state: Any, exc: Exception) -> str:
    """Текст отказа по коду приложения; занятость разговора — своей подписью."""
    code = str(getattr(exc, 'code', '') or '').strip()
    message = str(getattr(exc, 'message', '') or '').strip()
    if code == 'busy':
        return resolve('goals.error_busy', state.locale)
    if code:
        return translate_error(code, state.locale, message=message)
    return resolve('goals.error_action', state.locale)
