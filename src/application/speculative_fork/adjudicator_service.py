"""ForkAdjudicatorService: reverse-арбитраж после терминала спекулятивных веток.

Вызывается worker'ом на терминальном статусе запуска ветки. Пока вторая ветка
не терминальна, сервис ничего не меняет; затем CAS `running -> adjudicating`
сериализует конкурентные финалы. Один завершённый ответ становится победителем
без классификатора; два ответа проходят reverse-проверку судьи. Ошибка судьи
закрывает группу `failed` без выбора победителя. Тексты ответов в логи и
`adjudication` не попадают.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.events import RunStatus, is_terminal_run_status
from src.domain.speculative_fork import (
    AdjudicationOutcome,
    BranchAdjudication,
    ForkGroupKind,
    ForkGroupStatus,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.history import ConversationHistoryService
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import RunRepositoryPort
    from src.application.speculative_fork.dto import ForkBranchRecord
    from src.application.speculative_fork.ports import BranchAdjudicatorPort, ForkGroupRepositoryPort

__all__ = ['ForkAdjudicatorService']

_BRANCH_COUNT = 2

_log = logging.getLogger(__name__)


class ForkAdjudicatorService:
    """Оркестратор выбора победителя или ничьей спекулятивной группы."""

    def __init__(
        self,
        *,
        groups: ForkGroupRepositoryPort,
        runs: RunRepositoryPort,
        adjudicator: BranchAdjudicatorPort | None,
        conversations: ConversationRepositoryPort | None = None,
        history: ConversationHistoryService | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Сохранить хранилища, судью и часы."""
        self._groups = groups
        self._runs = runs
        self._adjudicator = adjudicator
        self._conversations = conversations
        self._history = history
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def on_branch_terminal(self, record: RunRecord) -> None:  # noqa: C901, PLR0911 - явные исходы арбитража
        """Обработать терминальный статус запуска ветки (идемпотентно)."""
        found = await self._groups.get_by_branch_run_id(record.run_id)
        if found is None:
            return
        group, _branch = found
        if group.user_id != record.user_id:
            _log.warning(
                'fork adjudication: запуск ветки не принадлежит владельцу группы',
                extra={'group_id': group.group_id, 'run_id': record.run_id},
            )
            return
        if group.kind is not ForkGroupKind.SPECULATIVE or group.status is not ForkGroupStatus.RUNNING:
            return
        branches = await self._groups.list_branches(group.group_id)
        if len(branches) != _BRANCH_COUNT:
            claimed = await self._groups.claim_adjudication(group.group_id, now=self._clock())
            if claimed is None:
                return
            await self._fail(
                group_id=group.group_id,
                error_code='branches_incomplete',
                adjudication={'outcome': 'error', 'reason': 'branches_incomplete'},
                outcome='error',
                reason='branches_incomplete',
                winner_index=None,
            )
            return
        run_map = await self._runs.get_many([branch.run_id for branch in branches])
        if len(run_map) != len(branches) or any(
            not is_terminal_run_status(run_map[branch.run_id].status) for branch in branches
        ):
            return
        claimed = await self._groups.claim_adjudication(group.group_id, now=self._clock())
        if claimed is None:
            return
        ordered = sorted(branches, key=lambda item: item.branch_index)
        completed = [branch for branch in ordered if run_map[branch.run_id].status is RunStatus.COMPLETED]
        if not completed:
            await self._fail(
                group_id=group.group_id,
                error_code='branches_failed',
                adjudication={'outcome': 'error', 'reason': 'branches_failed'},
                outcome='error',
                reason='branches_failed',
                winner_index=None,
            )
            return
        if len(completed) == 1:
            await self._decide(
                group_id=group.group_id,
                winner_branch_id=completed[0].branch_id,
                adjudication={
                    'outcome': AdjudicationOutcome.WINNER.value,
                    'winner_index': completed[0].branch_index,
                    'reason': 'single_completed',
                },
                outcome='winner',
                reason='single_completed',
                winner_index=completed[0].branch_index,
            )
            return
        texts = [await self._answer_text(branch) for branch in ordered]
        result = await self._adjudicate(group_id=group.group_id, first=texts[0], second=texts[1])
        if result.outcome is AdjudicationOutcome.WINNER:
            index = result.winner_index
            if index not in (0, 1):
                await self._fail(
                    group_id=group.group_id,
                    error_code='adjudicator_error',
                    adjudication={'outcome': 'error', 'reason': 'invalid_winner_index'},
                    outcome='error',
                    reason='invalid_winner_index',
                    winner_index=None,
                )
                return
            await self._decide(
                group_id=group.group_id,
                winner_branch_id=ordered[index].branch_id,
                adjudication=result.to_payload(),
                outcome='winner',
                reason=result.reason,
                winner_index=index,
                backend=result.backend,
            )
            return
        if result.outcome is AdjudicationOutcome.TIE:
            updated = await self._groups.complete_adjudication(
                group.group_id,
                status=ForkGroupStatus.TIED,
                winner_branch_id=None,
                adjudication=dict(result.to_payload()),
                now=self._clock(),
            )
            _log.info(
                'fork adjudication: ничья',
                extra={
                    'code': 'fork_group_adjudicated',
                    'group_id': group.group_id,
                    'outcome': AdjudicationOutcome.TIE.value,
                    'status': (updated.status.value if updated is not None else ForkGroupStatus.TIED.value),
                    'winner_index': None,
                    'reason': result.reason,
                    'backend': result.backend,
                    'error_code': None,
                },
            )
            return
        error_code = (
            'adjudicator_unavailable'
            if result.reason in {'disabled', 'decision_model_unavailable'}
            else 'adjudicator_error'
        )
        await self._fail(
            group_id=group.group_id,
            error_code=error_code,
            adjudication=result.to_payload(),
            outcome='error',
            reason=result.reason,
            winner_index=None,
            backend=result.backend,
            error_type=result.error_type,
        )

    async def _adjudicate(self, *, group_id: str, first: str, second: str) -> BranchAdjudication:
        """Вызвать судью, превратив любой сбой в техническую ошибку."""
        if self._adjudicator is None:
            return BranchAdjudication(
                outcome=AdjudicationOutcome.ERROR,
                reason='decision_model_unavailable',
                error_type='AdjudicatorMissing',
            )
        try:
            result = await self._adjudicator.adjudicate(
                group_id=group_id,
                first_answer=first,
                second_answer=second,
            )
        except Exception as exc:  # noqa: BLE001 - сбой судьи не выбирает победителя
            _log.warning(
                'fork adjudication: судья завершился сбоем',
                extra={'group_id': group_id, 'error_type': type(exc).__name__},
            )
            return BranchAdjudication(
                outcome=AdjudicationOutcome.ERROR,
                reason='adjudicator_exception',
                error_type=type(exc).__name__,
            )
        if not isinstance(result, BranchAdjudication):
            return BranchAdjudication(
                outcome=AdjudicationOutcome.ERROR,
                reason='invalid_adjudication',
                error_type=type(result).__name__,
            )
        return result

    async def _answer_text(self, branch: ForkBranchRecord) -> str:
        """Вернуть финальный текст ответа ветки без логирования содержимого."""
        try:
            if self._history is not None:
                message = await self._history.message_for_run(branch.run_id, role='assistant')
            elif self._conversations is not None:
                message = await self._conversations.get_message_by_run(branch.run_id, role='assistant')
            else:
                return ''
        except Exception as exc:  # noqa: BLE001 - сбой чтения ответа не выбирает победителя
            _log.warning(
                'fork adjudication: финальный ответ ветки недоступен',
                extra={'run_id': branch.run_id, 'error_type': type(exc).__name__},
            )
            return ''
        return message.content.strip() if message is not None else ''

    async def _decide(
        self,
        *,
        group_id: str,
        winner_branch_id: str,
        adjudication: dict[str, object],
        outcome: str,
        reason: str,
        winner_index: int | None,
        backend: str = '',
    ) -> None:
        """Записать статус `decided` с победителем и структурным логом."""
        updated = await self._groups.complete_adjudication(
            group_id,
            status=ForkGroupStatus.DECIDED,
            winner_branch_id=winner_branch_id,
            adjudication=dict(adjudication),
            now=self._clock(),
        )
        _log.info(
            'fork adjudication: победитель определён',
            extra={
                'code': 'fork_group_adjudicated',
                'group_id': group_id,
                'outcome': outcome,
                'status': (updated.status.value if updated is not None else ForkGroupStatus.DECIDED.value),
                'winner_index': winner_index,
                'winner_branch_id': winner_branch_id,
                'reason': reason,
                'backend': backend,
                'error_code': None,
            },
        )

    async def _fail(
        self,
        *,
        group_id: str,
        error_code: str,
        adjudication: dict[str, object],
        outcome: str,
        reason: str,
        winner_index: int | None,
        backend: str = '',
        error_type: str | None = None,
    ) -> None:
        """Закрыть группу `failed` без победителя и записать структурный WARNING."""
        updated = await self._groups.fail_group(
            group_id,
            error_code=error_code,
            adjudication=dict(adjudication),
            now=self._clock(),
        )
        _log.warning(
            'fork adjudication: группа завершилась без победителя',
            extra={
                'code': 'fork_group_adjudicated',
                'group_id': group_id,
                'outcome': outcome,
                'status': (updated.status.value if updated is not None else ForkGroupStatus.FAILED.value),
                'winner_index': winner_index,
                'reason': reason,
                'backend': backend,
                'error_code': error_code,
                'error_type': error_type,
            },
        )
