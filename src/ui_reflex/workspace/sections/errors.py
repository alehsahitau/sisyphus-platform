"""Безопасные тексты ошибок для UI: без секретов, URL и внутренних деталей."""

from __future__ import annotations

from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, KEYS, resolve
from src.ui_reflex.i18n.errors import error_key, translate_error

__all__ = ['decision_error', 'execution_unavailable_notice', 'llm_error', 'memory_error', 'token_error']

#: Язык серверных сообщений: причины отказа приходят литералами из application.
_SERVER_MESSAGE_LOCALE = 'ru'


def execution_unavailable_notice(fallback_reason: str | None, locale: str = DEFAULT_LOCALE) -> str:
    """Назвать причину, по которой чат не принимает ход.

    Причина `mode_inprocess` означает явно выбранный режим без исполнителя;
    любая другая непустая причина — потерянную PostgreSQL. Пустая причина
    даёт общий совет по режиму.
    """
    if fallback_reason == 'mode_inprocess':
        return resolve('chat.notice.execution_inprocess', locale)
    if fallback_reason:
        return resolve('chat.notice.execution_postgres', locale)
    return resolve('chat.notice.execution_worker', locale)


def memory_error(exc: Exception, locale: str = DEFAULT_LOCALE) -> str:
    """Безопасный текст ошибки памяти для UI."""
    code = str(getattr(exc, 'code', '') or '')
    if code and error_key(code) in KEYS:
        return translate_error(code, locale)
    return resolve('workspace.memory.error_action_failed', locale)


def llm_error(exc: Exception, locale: str = DEFAULT_LOCALE) -> str:
    """Безопасное сообщение об ошибке LLM-провайдера (без ключа и URL).

    У `invalid_command` каталог даёт общий текст «Команда отклонена», а причина
    лежит в серверном сообщении: пустое название, запрещённый адрес, нет модели.
    Без неё пользователь не понимает, что исправить в форме. Сообщения сервера
    написаны по-русски, поэтому дословно они показываются только русской локали:
    иначе английский интерфейс получил бы русскую строку. Локализованных причин
    в каталоге нет — там остаётся общая подпись.
    """
    code = str(getattr(exc, 'code', '') or '')
    message = str(getattr(exc, 'message', '') or '').strip()
    if code == 'invalid_command' and message and locale == _SERVER_MESSAGE_LOCALE:
        return message
    if code and error_key(code) in KEYS:
        return translate_error(code, locale)
    return message or resolve('workspace.settings.error_provider', locale)


def token_error(exc: Exception, locale: str = DEFAULT_LOCALE) -> str:
    """Безопасное сообщение об ошибке CLI-токена (без токена и идентификаторов).

    Причина `invalid_command` (пустое имя, предел активных токенов) приходит
    русским текстом сервера: без неё пользователь не понимает, что исправить.
    Показываем дословно только русской локали, как у LLM-провайдеров.
    """
    code = str(getattr(exc, 'code', '') or '')
    message = str(getattr(exc, 'message', '') or '').strip()
    if code == 'invalid_command' and message and locale == _SERVER_MESSAGE_LOCALE:
        return message
    if code and error_key(code) in KEYS:
        return translate_error(code, locale)
    return resolve('workspace.settings.error_token', locale)


def decision_error(exc: Exception, locale: str = DEFAULT_LOCALE) -> str:
    """Безопасное сообщение для ошибки решения HITL."""
    from src.application.errors import ApplicationError  # noqa: PLC0415 - ленивый импорт на границе UI

    if isinstance(exc, ApplicationError):
        return translate_error(exc.code, locale, message=exc.message)
    return resolve('workspace.approvals.error_decision', locale)
