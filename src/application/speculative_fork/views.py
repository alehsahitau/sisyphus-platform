"""Сборка безопасного `ForkGroupView` из durable-записей без текстов целиком."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from src.application.conversations.fork import fork_source_excerpt
from src.application.events import RunStatus
from src.application.speculative_fork.dto import ForkGroupBranchView, ForkGroupView
from src.domain.speculative_fork import BranchStrategy, ForkGroupKind

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.conversations.dto import MessageRecord
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import RunRepositoryPort
    from src.application.speculative_fork.dto import ForkBranchRecord, ForkGroupRecord

__all__ = ['build_fork_group_view']

_log = logging.getLogger(__name__)


async def build_fork_group_view(
    group: ForkGroupRecord,
    *,
    branches: Sequence[ForkBranchRecord],
    runs: RunRepositoryPort | None = None,
    conversations: ConversationRepositoryPort | None = None,
) -> ForkGroupView:
    """Собрать карточку группы с ветками, статусами и краткими выдержками."""
    ordered = sorted(branches, key=lambda item: item.branch_index)
    run_map: Mapping[str, RunRecord] = {}
    if runs is not None and ordered:
        try:
            run_map = await runs.get_many([item.run_id for item in ordered])
        except Exception as exc:  # noqa: BLE001 - статус ветки не должен ронять карточку
            _log.warning(
                'fork group view: статусы веток недоступны',
                extra={'group_id': group.group_id, 'error_type': type(exc).__name__},
            )
            run_map = {}
    branch_views: list[ForkGroupBranchView] = []
    conversation_by_branch: dict[str, str] = {}
    for branch in ordered:
        conversation_by_branch[branch.branch_id] = branch.conversation_id
        run = run_map.get(branch.run_id)
        run_status = run.status.value if run is not None else None
        excerpt = ''
        if (
            run is not None
            and run.status is RunStatus.COMPLETED
            and conversations is not None
            and run.user_id == group.user_id
        ):
            message: MessageRecord | None
            try:
                message = await conversations.get_message_by_run(branch.run_id, role='assistant')
            except Exception as exc:  # noqa: BLE001 - выдержка не должна ронять карточку
                _log.warning(
                    'fork group view: финальный ответ ветки недоступен',
                    extra={
                        'group_id': group.group_id,
                        'run_id': branch.run_id,
                        'error_type': type(exc).__name__,
                    },
                )
                message = None
            if message is not None and message.content.strip():
                excerpt = fork_source_excerpt(message.content)
        strategy = branch.strategy if isinstance(branch.strategy, BranchStrategy) else BranchStrategy(branch.strategy)
        branch_views.append(
            ForkGroupBranchView(
                branch_id=branch.branch_id,
                branch_index=branch.branch_index,
                strategy=strategy,
                conversation_id=branch.conversation_id,
                run_status=run_status,
                excerpt=excerpt,
                adopted=branch.adopted_at is not None,
            )
        )
    outcome, reason, confidence = _adjudication_summary(group.adjudication)
    winner_conversation = (
        conversation_by_branch.get(group.winner_branch_id) if group.winner_branch_id is not None else None
    )
    kind = group.kind if isinstance(group.kind, ForkGroupKind) else ForkGroupKind(group.kind)
    return ForkGroupView(
        group_id=group.group_id,
        kind=kind,
        status=group.status,
        suggestion=group.suggestion,
        source_conversation_id=group.source_conversation_id,
        source_run_id=group.source_run_id,
        source_title=group.source_title,
        source_excerpt=group.source_excerpt,
        confidence=group.confidence,
        winner_branch_id=group.winner_branch_id,
        winner_conversation_id=winner_conversation,
        adjudication_outcome=outcome,
        adjudication_reason=reason,
        adjudication_confidence=confidence,
        error_code=group.error_code,
        created_at=group.created_at,
        updated_at=group.updated_at,
        decided_at=group.decided_at,
        finished_at=group.finished_at,
        branches=tuple(branch_views),
    )


def _adjudication_summary(adjudication: Mapping[str, Any] | None) -> tuple[str | None, str | None, float | None]:
    """Извлечь из JSONB только машинные outcome/reason/confidence."""
    if not isinstance(adjudication, Mapping):
        return None, None, None
    outcome = adjudication.get('outcome')
    reason = adjudication.get('reason')
    confidence = adjudication.get('confidence')
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        numeric_confidence = None
    else:
        numeric_confidence = float(confidence)
        if not math.isfinite(numeric_confidence) or not 0.0 <= numeric_confidence <= 1.0:
            numeric_confidence = None
    return (
        str(outcome) if isinstance(outcome, str) and outcome else None,
        str(reason) if isinstance(reason, str) and reason else None,
        numeric_confidence,
    )
