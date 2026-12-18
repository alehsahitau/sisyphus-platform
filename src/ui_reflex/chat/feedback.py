"""Оценки ответов чата: чтение, переключение и снятие лайка.

Оценка — сигнал предпочтений, а не история: она не меняет ответ и запуск.
Event-хендлер `ChatState.rate_message` остаётся в состоянии, здесь — разбор
текущей оценки и запись результата в проекцию.
"""

from __future__ import annotations

from typing import Any, Protocol, cast

from src.application.errors import ApplicationError
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve
from src.ui_reflex.i18n.errors import translate_error

__all__ = ['FeedbackView', 'current_rating', 'load_feedback', 'rate_message', 'rating_target', 'with_rating']

_log = get_logger(__name__)

#: Оценки, которые принимает кнопка: полезно/не полезно.
_RATINGS = frozenset({'1', '-1'})

_SAVE_FAILED_KEY = 'chat.feedback.save_failed'


class FeedbackView(Protocol):
    """Поля состояния, которые меняет оценка ответа.

    Тон пишется вместе с текстом: иначе отказ сохранения наследует заливку
    прошлой плашки (например, зелёную «успех») и выглядит подтверждением.
    """

    _messages: list[dict[str, str]]
    notice: str
    notice_kind: str


def _is_assistant_for_run(item: dict[str, str], run_id: str) -> bool:
    """Оценка относится только к ответу ассистента, а не к вопросу того же запуска."""
    return item.get('role') == 'assistant' and item.get('run_id') == run_id


def current_rating(messages: list[dict[str, str]], run_id: str) -> str:
    """Текущая оценка ответа запуска; `0` — оценки нет."""
    return next((item.get('rating', '0') for item in messages if _is_assistant_for_run(item, run_id)), '0')


def rating_target(messages: list[dict[str, str]], *, run_id: str, rating: str) -> int | None:
    """Целевое значение оценки; `None` — клиент прислал недопустимую кнопку.

    Повторный клик по активной кнопке снимает оценку (`0`), клик по
    противоположной — заменяет её.
    """
    if rating not in _RATINGS:
        return None
    return 0 if current_rating(messages, run_id) == rating else int(rating)


def with_rating(messages: list[dict[str, str]], *, run_id: str, effective: int) -> list[dict[str, str]]:
    """Проекция сообщений с оценкой, которую подтвердил сервер."""
    return [{**item, 'rating': str(effective)} if _is_assistant_for_run(item, run_id) else item for item in messages]


async def rate_message(
    view: FeedbackView,
    container: Any,
    *,
    user_id: str,
    conversation_id: str,
    run_id: str,
    rating: str,
    locale: str = DEFAULT_LOCALE,
) -> None:
    """Поставить, заменить или снять оценку ответа.

    Владелец разговора проверяется use case'ом; сбой записи показывает notice и
    не блокирует остальной чат.
    """
    target = rating_target(view._messages, run_id=run_id, rating=rating)
    if target is None:
        return
    try:
        effective = await container.rate_assistant_message_use_case.execute(
            user_id=user_id,
            conversation_id=conversation_id,
            run_id=run_id,
            rating=target,
        )
    except ApplicationError as exc:
        view.notice = translate_error(exc.code, locale, message=exc.message)
        view.notice_kind = 'error'
        return
    except Exception as exc:  # noqa: BLE001 - граница адаптера
        _log.warning('reflex: оценка не сохранена', extra={'error_type': type(exc).__name__})
        view.notice = resolve(_SAVE_FAILED_KEY, locale)
        view.notice_kind = 'error'
        return
    view._messages = with_rating(view._messages, run_id=run_id, effective=effective)


async def load_feedback(container: Any, *, user_id: str, conversation_id: str) -> dict[str, int]:
    """Прочитать оценки разговора; сбой не ломает историю."""
    try:
        return cast(
            'dict[str, int]',
            await container.list_message_feedback_query.execute(
                user_id=user_id,
                conversation_id=conversation_id,
            ),
        )
    except Exception as exc:  # noqa: BLE001 - оценки не должны ломать чат
        _log.warning('reflex: оценки не прочитаны', extra={'error_type': type(exc).__name__})
        return {}
