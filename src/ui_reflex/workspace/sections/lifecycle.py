"""Действия с данными пользователя: удаление аккаунта."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve
from src.ui_reflex.workspace.sections.errors import memory_error

if TYPE_CHECKING:
    from src.bootstrap import AppContainer

__all__ = ['LifecycleStateView', 'delete_account']

_log = get_logger(__name__)


class LifecycleStateView(Protocol):
    """Поля состояния, нужные действиям с данными."""

    notice: str
    locale: str

    def _reset_after_auth(self) -> None:
        """Очистить персональные read-модели после удаления аккаунта."""
        ...


def _locale(view: LifecycleStateView) -> str:
    """Язык представления; фейк без поля получает RU-фолбэк."""
    return str(getattr(view, 'locale', DEFAULT_LOCALE))


_RESET_HOOKS = (
    'reset_goals_state',
    'reset_research_state',
    'reset_notifications_state',
    'reset_memory_state',
    'reset_mcp_state',
    'reset_llm_state',
    'reset_cli_tokens_state',
    'reset_runs_state',
    'reset_docs_state',
)


async def _reset_substates(view: LifecycleStateView) -> None:
    """Очистить данные разделов после удаления аккаунта."""
    for name in _RESET_HOOKS:
        hook = getattr(view, name, None)
        if hook is not None:
            await hook()


async def delete_account(
    view: LifecycleStateView,
    container: AppContainer,
    *,
    user_id: str,
    form_data: dict[str, str] | None,
) -> bool:
    """Удалить аккаунт после подтверждения.

    Returns:
        `True`, если UI должен разлогинить сессию; `False` — удаление не
        выполнено, причина остаётся в `notice` и сессия сохраняется.
    """
    if str((form_data or {}).get('confirm') or '').strip().upper() != 'УДАЛИТЬ':
        view.notice = resolve('workspace.lifecycle.notice_account_confirm', _locale(view))
        return False
    try:
        await container.delete_account_use_case.execute(user_id=user_id, actor_user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        # Ошибка удаления не должна разлогинивать: иначе причина не будет видна.
        _log.error(
            'workspace: удаление аккаунта не выполнено',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        view.notice = memory_error(exc, _locale(view))
        return False
    view._reset_after_auth()
    await _reset_substates(view)
    view.notice = resolve('workspace.lifecycle.notice_account_deleted', _locale(view))
    _log.info('workspace: аккаунт удалён', extra={'user_id': user_id})
    return True
