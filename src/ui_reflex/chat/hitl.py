"""HITL-решения чата: id предложений, применение решения и продолжение запуска.

Event-хендлеры `ChatState.decide` и его тело остаются в состоянии: `yield`
событий — контракт Reflex. Здесь — durable-сценарий решения и resume, общий с
`workspace/approvals.py` на уровне вызова `ResumeRunUseCase`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, cast

from src.application.errors import ApplicationError
from src.application.events import EventKind
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve
from src.ui_reflex.i18n.errors import translate_error
from src.ui_reflex.workspace.sections.approvals import resume_run
from src.ui_reflex.workspace.sections.errors import decision_error

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.approvals.dto import ApprovalResult, Proposal
    from src.application.runs.dto import RunEventRecord

__all__ = ['HitlChatView', 'apply_decision', 'approval_ids', 'resume_after_decision']

_log = get_logger(__name__)

_GENERIC_RESUME_FAILURE_KEY = 'chat.hitl.resume_failed'


class HitlChatView(Protocol):
    """Поля состояния, которые меняет решение HITL.

    Тон пишется вместе с текстом: без него отказ наследует заливку прошлого
    сообщения (например, зелёную «успех») и выглядит подтверждением.
    """

    notice: str
    notice_kind: str


def approval_ids(records: Sequence[RunEventRecord]) -> set[str]:
    """Собрать id предложений, которые нужно показать в карточках."""
    identifiers: set[str] = set()
    for record in records:
        if record.kind is EventKind.APPROVAL_REQUESTED:
            identifiers.update(str(item) for item in record.payload.get('proposal_ids') or [])
    return identifiers


async def apply_decision(
    view: HitlChatView,
    container: Any,
    *,
    user_id: str,
    proposal_id: str,
    decision: str,
    comment: str = '',
    locale: str = DEFAULT_LOCALE,
) -> ApprovalResult | None:
    """Записать решение по предложению; `None` — отказ уже показан в `notice`.

    Владелец предложения и допустимость решения проверяются use case'ом:
    клиентский `proposal_id` недоверенный. Причина отказа не логируется:
    в лог идут только булевы признаки и машинный код ошибки.
    """
    try:
        return cast(
            'ApprovalResult | None',
            await container.resolve_approval_use_case.execute(
                actor_user_id=user_id,
                proposal_id=proposal_id,
                decision=decision,
                comment=comment,
            ),
        )
    except ApplicationError as exc:
        _log.error(
            'reflex: решение HITL отклонено',
            extra={
                'user_id': user_id,
                'proposal_id': proposal_id,
                'decision': decision,
                'code': exc.code,
                'error_type': type(exc).__name__,
                'has_comment': bool(comment),
            },
        )
        view.notice = translate_error(exc.code, locale, message=exc.message)
        view.notice_kind = 'error'
        return None
    except Exception as exc:  # noqa: BLE001 - широкий перехват на границе адаптера
        _log.error(
            'reflex: решение не применено',
            extra={'proposal_id': proposal_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        view.notice = decision_error(exc, locale)
        view.notice_kind = 'error'
        return None


async def resume_after_decision(
    view: HitlChatView,
    container: Any,
    *,
    user_id: str,
    proposal: Proposal,
    decisions: tuple[dict[str, str], ...],
    reply: str,
    locale: str = DEFAULT_LOCALE,
) -> bool:
    """Продолжить запуск, когда batch решён полностью.

    Возвращает `True`, если worker принял resume. Решение остаётся durable при
    любом исходе, поэтому сбой продолжения не отменяет ответ `reply`.
    """
    try:
        await resume_run(
            container,
            user_id=user_id,
            run_id=proposal.run_id,
            decisions=decisions,
        )
    except ApplicationError as exc:
        _log.error(
            'reflex: resume запуска не выполнен',
            extra={
                'user_id': user_id,
                'run_id': proposal.run_id,
                'code': exc.code,
                'error_type': type(exc).__name__,
            },
        )
        view.notice = resolve(
            'chat.hitl.resume_error',
            locale,
            reply=reply,
            message=translate_error(exc.code, locale, message=exc.message),
        )
        view.notice_kind = 'error'
        return False
    except Exception as exc:  # noqa: BLE001 - широкий перехват на границе адаптера
        _log.error(
            'reflex: resume завершился сбоем',
            extra={'run_id': proposal.run_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        view.notice = resolve(
            'chat.hitl.resume_error', locale, reply=reply, message=resolve(_GENERIC_RESUME_FAILURE_KEY, locale)
        )
        view.notice_kind = 'error'
        return False
    return True
