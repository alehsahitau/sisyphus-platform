"""Явные действия владельца: решение по предложению и выбор ветки."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.speculative_fork.dto import (
    AdoptSpeculativeBranchCommand,
    ResolveForkProposalCommand,
)
from src.application.speculative_fork.views import build_fork_group_view
from src.domain.speculative_fork import ForkGroupKind, ForkGroupStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.runs.ports import RunRepositoryPort
    from src.application.speculative_fork.dto import ForkGroupRecord, ForkGroupView
    from src.application.speculative_fork.ports import ForkGroupRepositoryPort

__all__ = ['AdoptSpeculativeBranchUseCase', 'ResolveForkProposalUseCase']

_log = logging.getLogger(__name__)


def _require_text(value: object, *, label: str) -> str:
    """Проверить непустую строку и вернуть её без краевых пробелов."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidCommandError(f'Не указан {label}.', details={'reason': 'required'})
    return value.strip()


class ResolveForkProposalUseCase:
    """Принять или отклонить durable-предложение ForkAdvisor без запуска run."""

    def __init__(
        self,
        *,
        groups: ForkGroupRepositoryPort,
        runs: RunRepositoryPort,
        conversations: ConversationRepositoryPort | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Сохранить зависимость и часы."""
        self._groups = groups
        self._runs = runs
        self._conversations = conversations
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(
        self,
        command: ResolveForkProposalCommand | None = None,
        *,
        user_id: str = '',
        group_id: str = '',
        action: str = '',
    ) -> ForkGroupView:
        """Применить явное действие к предложению владельца (идемпотентно для повтора)."""
        resolved = command or ResolveForkProposalCommand(user_id=user_id, group_id=group_id, action=action)
        owner = _require_text(resolved.user_id, label='пользователь')
        target = _require_text(resolved.group_id, label='группа ветвления')
        normalized_action = str(resolved.action or '').strip().lower()
        if normalized_action not in {'accept', 'dismiss'}:
            raise InvalidCommandError(
                'Неизвестное действие по предложению ветвления.',
                details={'reason': 'invalid_fork_action', 'action': normalized_action},
            )
        record = await self._groups.get_for_user(user_id=owner, group_id=target)
        if record is None:
            raise NotFoundError('Группа ветвления не найдена.', details={'group_id': target})
        if record.kind is not ForkGroupKind.PROPOSAL:
            raise InvalidCommandError(
                'Группа не является предложением ветвления.',
                details={'reason': 'not_fork_proposal', 'kind': record.kind.value},
            )
        desired = ForkGroupStatus.ACCEPTED if normalized_action == 'accept' else ForkGroupStatus.DISMISSED
        if record.status is desired:
            return await self._view(record)
        if record.status is not ForkGroupStatus.PROPOSED:
            raise InvalidCommandError(
                'Предложение уже обработано другим действием.',
                details={'reason': 'fork_proposal_resolved', 'status': record.status.value},
            )
        updated = await self._groups.resolve_proposal(
            user_id=owner,
            group_id=target,
            action=normalized_action,
            now=self._clock(),
        )
        if updated is None:
            current = await self._groups.get_for_user(user_id=owner, group_id=target)
            if current is not None and current.status is desired:
                return await self._view(current)
            raise InvalidCommandError(
                'Предложение уже обработано другим действием.',
                details={
                    'reason': 'fork_proposal_resolved',
                    'status': current.status.value if current is not None else '',
                },
            )
        _log.info(
            'fork proposal: решение владельца сохранено',
            extra={
                'code': 'fork_proposal_resolved',
                'group_id': target,
                'user_id': owner,
                'action': normalized_action,
                'status': desired.value,
            },
        )
        return await self._view(updated)

    async def _view(self, record: ForkGroupRecord) -> ForkGroupView:
        """Собрать карточку предложения (веток у proposal нет)."""
        branches = await self._groups.list_branches(record.group_id)
        return await build_fork_group_view(
            record,
            branches=branches,
            runs=self._runs,
            conversations=self._conversations,
        )


class AdoptSpeculativeBranchUseCase:
    """Явно принять одну из спекулятивных веток владельцем (идемпотентно)."""

    def __init__(
        self,
        *,
        groups: ForkGroupRepositoryPort,
        runs: RunRepositoryPort,
        conversations: ConversationRepositoryPort | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Сохранить зависимость и часы."""
        self._groups = groups
        self._runs = runs
        self._conversations = conversations
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(
        self,
        command: AdoptSpeculativeBranchCommand | None = None,
        *,
        user_id: str = '',
        group_id: str = '',
        branch_id: str = '',
    ) -> ForkGroupView:
        """Отметить ветку принятой и вернуть обновлённую карточку группы."""
        resolved = command or AdoptSpeculativeBranchCommand(
            user_id=user_id,
            group_id=group_id,
            branch_id=branch_id,
        )
        owner = _require_text(resolved.user_id, label='пользователь')
        target = _require_text(resolved.group_id, label='группа ветвления')
        branch = _require_text(resolved.branch_id, label='ветка')
        record = await self._groups.get_for_user(user_id=owner, group_id=target)
        if record is None:
            raise NotFoundError('Группа ветвления не найдена.', details={'group_id': target})
        if record.kind is not ForkGroupKind.SPECULATIVE:
            raise InvalidCommandError(
                'Группа не является спекулятивным ветвлением.',
                details={'reason': 'not_speculative_fork', 'kind': record.kind.value},
            )
        adopted = await self._groups.adopt_branch(
            user_id=owner,
            group_id=target,
            branch_id=branch,
            now=self._clock(),
        )
        if adopted is None:
            raise NotFoundError('Ветка не найдена.', details={'group_id': target, 'branch_id': branch})
        group, branch_record = adopted
        _log.info(
            'fork branch: ветка принята владельцем',
            extra={
                'code': 'fork_branch_adopted',
                'group_id': target,
                'branch_id': branch_record.branch_id,
                'branch_index': branch_record.branch_index,
                'user_id': owner,
            },
        )
        branches = await self._groups.list_branches(target)
        return await build_fork_group_view(
            group,
            branches=branches,
            runs=self._runs,
            conversations=self._conversations,
        )
