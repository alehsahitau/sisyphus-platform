"""`POST /proposals/{id}/decision`: HITL-решение и best-effort продолжение запуска.

Решение durable и идемпотентно по `proposal_id`: повтор возвращает сохранённое
решение, противоположное — 409 с текущим состоянием. Продолжение (`requeue`)
идемпотентно и делается в том же запросе; его сбой не отменяет решение — клиент
видит `resume.status='failed'` и повторяет POST. Web-клиент имеет собственный
`resume_after_decision` как страховку, поэтому двойной вызов безопасен.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.approvals.dto import approval_status_text
from src.application.approvals.resume_run import ResumeCommand
from src.application.errors import ApplicationError, BusyError
from src.application.events import is_terminal_run_status
from src.infrastructure.logging import get_logger
from src.ui_reflex.api.auth import principal
from src.ui_reflex.api.writes.common import (
    WriteRejectionError,
    app_container,
    read_json_object,
    reject_unknown_fields,
    run_status_value,
    write_endpoint,
    write_response,
)
from src.ui_reflex.api.writes.limits import MAX_DECISION_COMMENT_CHARS

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

    from src.application.approvals.dto import ApprovalResult
    from src.bootstrap import AppContainer

__all__ = ['post_proposal_decision']

_log = get_logger(__name__)

_ALLOWED_FIELDS = frozenset({'decision', 'comment'})

_DECISIONS = frozenset({'approve', 'reject'})


@write_endpoint
async def post_proposal_decision(request: Request) -> Response:
    """Применить решение человека и поставить продолжение, если batch решён."""
    session = principal(request)
    payload = await read_json_object(request)
    reject_unknown_fields(payload, _ALLOWED_FIELDS)
    decision = _read_decision(payload)
    comment = _read_comment(payload)
    proposal_id = str(request.path_params.get('proposal_id') or '')
    container = app_container()
    result = await container.resolve_approval_use_case.execute(
        actor_user_id=session.user_id,
        proposal_id=proposal_id,
        decision=decision,
        comment=comment,
    )
    run_id = result.proposal.run_id
    # Продолжение ставится и на конфликтном пути: первый запрос мог записать
    # решение, но не успеть поставить requeue; повтор идемпотентен.
    resume = await _requeue(container, result, actor_user_id=session.user_id)
    run_status = await run_status_value(container, user_id=session.user_id, run_id=run_id)
    if result.decision.decision != decision:
        raise WriteRejectionError(
            409,
            'already_resolved',
            'Решение уже принято.',
            params={
                'proposal_id': proposal_id,
                'current_decision': result.decision.decision,
                'proposal_status': result.proposal.status.value,
                'run_status': run_status,
            },
        )
    return write_response(
        {
            'ok': True,
            'proposal_id': result.proposal.proposal_id,
            'run_id': run_id,
            'decision': result.decision.decision,
            'applied': result.applied,
            'proposal_status': result.proposal.status.value,
            'run_status': run_status,
            'resume': resume,
            'status_message': approval_status_text(
                str(getattr(result, 'status_message', '') or ''),
                getattr(result, 'status_params', None),
                pending=not result.resume_decisions,
                locale=session.locale,
            ),
        }
    )


def _read_decision(payload: dict[str, object]) -> str:
    """Прочитать решение; всё, кроме `approve`/`reject`, — отказ формы."""
    raw = payload.get('decision')
    if not isinstance(raw, str) or raw.strip().lower() not in _DECISIONS:
        raise WriteRejectionError(
            422,
            'invalid_command',
            'Решение должно быть approve или reject.',
            params={'reason': 'invalid_decision'},
        )
    return raw.strip().lower()


def _read_comment(payload: dict[str, object]) -> str:
    """Прочитать необязательный комментарий к решению."""
    raw = payload.get('comment')
    if raw is None:
        return ''
    if not isinstance(raw, str):
        raise WriteRejectionError(
            422,
            'invalid_command',
            'Комментарий должен быть строкой.',
            params={'reason': 'invalid_field', 'field': 'comment'},
        )
    comment = raw.strip()
    if len(comment) > MAX_DECISION_COMMENT_CHARS:
        raise WriteRejectionError(
            422,
            'invalid_command',
            f'Комментарий длиннее {MAX_DECISION_COMMENT_CHARS} символов.',
            params={'reason': 'comment_too_long', 'limit': MAX_DECISION_COMMENT_CHARS},
        )
    return comment


async def _requeue(
    container: AppContainer,
    result: ApprovalResult,
    *,
    actor_user_id: str,
) -> dict[str, object]:
    """Поставить продолжение по сохранённым решениям; сбой не отменяет решение.

    `ResumeRunUseCase.execute` — async-генератор: без прокрутки тело не
    выполнится, и run останется `awaiting_decision`.
    """
    if not result.resume_decisions:
        return {'requested': False, 'status': 'not_needed'}
    run_id = result.proposal.run_id
    stream = container.resume_run_use_case.execute(
        ResumeCommand(
            actor_user_id=actor_user_id,
            run_id=run_id,
            decisions=result.resume_decisions,
        )
    )
    try:
        async for _ in stream:
            pass
    except BusyError as exc:
        status = await run_status_value(container, user_id=actor_user_id, run_id=run_id)
        resume_status = _resume_status_for_busy(status)
        _log.warning(
            'решение: продолжение не требуется',
            extra={
                'run_id': run_id,
                'proposal_id': result.proposal.proposal_id,
                'code': exc.code,
                'resume_status': resume_status,
            },
        )
        return {'requested': True, 'status': resume_status}
    except ApplicationError as exc:
        _log.warning(
            'решение: продолжение не поставлено',
            extra={'run_id': run_id, 'proposal_id': result.proposal.proposal_id, 'code': exc.code},
        )
        return {'requested': True, 'status': 'failed', 'error_code': exc.code}
    except Exception as exc:  # noqa: BLE001 - решение durable, повтор POST безопасен
        _log.warning(
            'решение: продолжение не поставлено',
            extra={
                'run_id': run_id,
                'proposal_id': result.proposal.proposal_id,
                'error_type': type(exc).__name__,
            },
            exc_info=True,
        )
        return {'requested': True, 'status': 'failed', 'error_code': 'internal'}
    return {'requested': True, 'status': 'requeued'}


def _resume_status_for_busy(run_status: str | None) -> str:
    """Различить «продолжение уже запрошено» и «уже не нужно» по статусу.

    Терминальный запуск продолжать нечем; любой нефинальный уже получил (или
    получит при повторе POST) продолжение, поэтому повторный POST не нужен.
    """
    if run_status is not None and is_terminal_run_status(run_status):
        return 'not_needed'
    return 'already_requested'
