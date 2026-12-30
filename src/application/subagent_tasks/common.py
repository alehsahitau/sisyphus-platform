"""Общие проверки жизненного цикла фоновых задач саб-агентов."""

from __future__ import annotations

from datetime import UTC
from typing import TYPE_CHECKING

from src.application.errors import ForbiddenError, InvalidCommandError
from src.application.events import RunStatus

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.runs.dto import RunRecord

__all__ = [
    'BACKGROUND_TASKS_WINDOW',
    'SUBAGENT_ROOT_RUN_METADATA_KEY',
    'background_tasks_revision',
    'ensure_parent_fencing',
    'require_non_empty',
    'require_user',
    'subagent_run_agent_id',
]

#: Ключ metadata служебного входа followup: корневой запуск исходной цепочки.
SUBAGENT_ROOT_RUN_METADATA_KEY = 'root_run_id'

#: Окно последних задач разговора, которое читают карточки и сводка состояния.
BACKGROUND_TASKS_WINDOW = 20


def require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца из серверного контекста."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь фоновой задачи.')
    return user_id.strip()


def require_non_empty(value: object, *, field: str, message: str) -> str:
    """Проверить непустую строку аргумента сценария."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidCommandError(message, details={'field': field})
    return value.strip()


def background_tasks_revision(
    *,
    count: int,
    active: int,
    undelivered: int,
    updated_at: datetime | None,
) -> str:
    """Каноническая ревизия набора фоновых задач разговора.

    Формат одинаков для read-модели и UI-проекции, чтобы начальный ключ
    карточек совпадал с первым снимком watcher-а и не вызывал лишний запрос.
    Пустая строка означает отсутствие задач.
    """
    if count <= 0:
        return ''
    stamp = ''
    if updated_at is not None:
        aware = updated_at.astimezone(UTC) if updated_at.tzinfo is not None else updated_at.replace(tzinfo=UTC)
        stamp = aware.isoformat()
    return f'{count}:{active}:{undelivered}:{stamp}'


def subagent_run_agent_id(agent_name: str) -> str:
    """Вернуть внутренний id агента-воркера в реестре."""
    normalized = agent_name.strip()
    return normalized if normalized.startswith('subagent.') else f'subagent.{normalized}'


def ensure_parent_fencing(
    run: RunRecord | None,
    *,
    user_id: str,
    parent_conversation_id: str,
    worker_id: str,
    attempt: int,
) -> RunRecord:
    """Проверить, что родительский запуск принадлежит попытке и ещё исполняется.

    Устаревшая попытка после перехвата lease не должна создавать фоновые
    задачи: иначе дубль tool call породил бы вторую задачу или поколение.
    """
    if run is None or run.user_id != user_id or run.conversation_id != parent_conversation_id:
        raise ForbiddenError('Контекст родительского запуска недействителен.')
    if run.status is not RunStatus.RUNNING:
        raise ForbiddenError(
            'Фоновая задача создаётся только из исполняющегося запуска.',
            details={'reason': 'parent_not_running', 'status': run.status.value},
        )
    if run.leased_by != worker_id or run.attempt != attempt:
        raise ForbiddenError(
            'Попытка запуска устарела и не может управлять фоновыми задачами.',
            details={'reason': 'stale_attempt'},
        )
    if run.cancel_requested_at is not None:
        raise ForbiddenError(
            'Запуск отменяется: новые фоновые задачи не создаются.',
            details={'reason': 'parent_cancelled'},
        )
    return run
