"""Read-модель раздела «Токены CLI»: список, одноразовый показ и отзыв.

Сырой токен — осознанное исключение из правила «секрет не в публичном
состоянии»: пользователь обязан увидеть его один раз. Поэтому он живёт в
публичном поле до `dismiss`, ухода из раздела или сброса principal — и никуда
больше не попадает: ни в лог, ни в БД, ни в URL.

Логика без Reflex: `CliTokensState` только вызывает эти функции, поэтому
сценарий проверяется unit-тестом без поднятия рантайма.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from src.application.identity.api_tokens import MAX_ACTIVE_TOKENS_PER_USER
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve
from src.ui_reflex.projection import iso_moment_value
from src.ui_reflex.workspace.sections.errors import token_error
from src.ui_reflex.workspace.sections.notices import settle_load_notice

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.application.identity.dto import ApiTokenSummary
    from src.bootstrap import AppContainer

__all__ = ['CliTokensView', 'create_token', 'load_tokens', 'revoke_token']

_log = get_logger(__name__)

#: Подпись префикса: многоточие показывает, что строка обрезана.
_PREFIX_SUFFIX = '…'


class CliTokensView(Protocol):
    """Поля состояния, которые обновляет раздел."""

    cli_tokens: list[dict[str, str]]
    new_cli_token: str
    cli_tokens_notice: str
    cli_tokens_notice_kind: str
    cli_tokens_limit_reached: bool
    locale: str


def _locale(view: CliTokensView) -> str:
    """Язык представления; фейк без поля получает RU-фолбэк."""
    return str(getattr(view, 'locale', DEFAULT_LOCALE))


def _notify(view: CliTokensView, text: str, kind: str = 'info') -> None:
    """Записать сообщение и его тон одной операцией: иначе цвет отстаёт от текста."""
    view.cli_tokens_notice = text
    view.cli_tokens_notice_kind = kind


def _row(summary: ApiTokenSummary) -> dict[str, str]:
    """Строка списка: только публичные метаданные, без хеша и сырого токена."""
    return {
        'token_id': summary.token_id,
        'name': summary.name,
        'prefix': f'{summary.token_prefix}{_PREFIX_SUFFIX}',
        'created_at': iso_moment_value(summary.created_at),
        'last_used_at': iso_moment_value(summary.last_used_at),
        'revoked': '1' if summary.revoked_at is not None else '0',
    }


def _is_active(summary: ApiTokenSummary, now: datetime) -> bool:
    """Активен ли токен: не отозван и не истёк (тот же предикат, что у сервера)."""
    if summary.revoked_at is not None:
        return False
    return summary.expires_at is None or summary.expires_at > now


async def load_tokens(
    view: CliTokensView,
    container: AppContainer,
    *,
    user_id: str,
    keep_notice: bool = False,
) -> None:
    """Прочитать токены владельца и отметить достижение предела.

    `keep_notice` — перечитывание по следам действия: его сообщение остаётся на
    экране, а обычная загрузка раздела сообщение заменяет объяснением состояния.
    """
    try:
        rows = await container.list_api_tokens_query.execute(user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - каталог не должен ломать настройки
        _log.warning(
            'workspace: CLI-токены не прочитаны',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
        view.cli_tokens = []
        view.cli_tokens_limit_reached = False
        _notify(view, resolve('workspace.settings.notice_token_load_failed', _locale(view)), 'error')
        return
    view.cli_tokens = [_row(item) for item in rows]
    # Активный — это и «не отозван», и «не истёк»: срок задаёт API, форма его
    # пока не предлагает, но счётчик обязан совпадать с серверным пределом.
    now = datetime.now(tz=UTC)
    active = sum(1 for item in rows if _is_active(item, now))
    view.cli_tokens_limit_reached = active >= MAX_ACTIVE_TOKENS_PER_USER
    explanation = resolve('settings.cli_tokens_limit', _locale(view)) if view.cli_tokens_limit_reached else ''
    settle_load_notice(
        lambda text: _notify(view, text),
        explanation=explanation,
        keep_notice=keep_notice,
        current_notice=view.cli_tokens_notice,
    )


async def create_token(
    view: CliTokensView,
    container: AppContainer,
    *,
    user_id: str,
    form_data: dict[str, str] | None,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Создать токен и раскрыть его значение ровно один раз."""
    name = str((form_data or {}).get('name') or '').strip()
    if not name:
        _notify(view, resolve('workspace.settings.notice_token_name_required', _locale(view)), 'error')
        return
    try:
        issued = await container.create_api_token_use_case.execute(user_id=user_id, name=name)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'CLI-токен не создан',
            extra={'user_id': user_id, 'error_type': type(exc).__name__, 'code': str(getattr(exc, 'code', '') or '')},
        )
        _notify(view, token_error(exc, _locale(view)), 'error')
        return
    view.new_cli_token = issued.token
    _notify(view, resolve('workspace.settings.notice_token_created', _locale(view)), 'success')
    await reload()


async def revoke_token(
    view: CliTokensView,
    container: AppContainer,
    *,
    user_id: str,
    token_id: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Отозвать токен владельца; чужой и несуществующий дают один и тот же отказ."""
    try:
        await container.revoke_api_token_use_case.execute(user_id=user_id, token_id=token_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'CLI-токен не отозван',
            extra={'user_id': user_id, 'token_id': token_id, 'error_type': type(exc).__name__},
        )
        _notify(view, token_error(exc, _locale(view)), 'error')
        return
    _notify(view, resolve('workspace.settings.notice_token_revoked', _locale(view)), 'success')
    await reload()
