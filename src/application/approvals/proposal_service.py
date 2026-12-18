"""Durable-предложения HITL: карточки подтверждения вызова внешних инструментов.

Каждое предложение создаётся только сервером из аргументов tool call'а,
остановленного HITL: обращение в поддержку собирает gateway по диагностике
запуска, пользовательский MCP-инструмент карточкирует свои аргументы.
Созданное предложение — единственный источник данных для карточки
подтверждения и последующего resume.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src.application.approvals.dto import Proposal, ProposalStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.approvals.dto import ProposalDraft as ProposalDraftType
    from src.application.approvals.ports import ProposalRepositoryPort
    from src.application.support.ports import SupportProposalGatewayPort

# Прикладной слой не импортирует infrastructure: namespace `src.*` подключён в setup_logging.
_log = logging.getLogger(__name__)

#: Имя инструмента, готовящего обращение в поддержку после подтверждения.
PROPOSE_SUPPORT_ISSUE_TOOL = 'propose_support_issue'

#: Namespace пользовательских/админских MCP-инструментов.
MCP_TOOL_PREFIX = 'mcp__'

#: Секция предложения обращения в поддержку.
SUPPORT_ISSUE_SECTION = 'support_issue'

#: Виды предложений: подтверждение разрешает side effect после resume,
#: а не применяет правку к пользовательским данным.
SIDE_EFFECT_KINDS: frozenset[str] = frozenset({'mcp_tool', SUPPORT_ISSUE_SECTION})

#: Максимум символов аргументов внешнего инструмента в карточке подтверждения.
_MAX_TOOL_ARGS_CHARS = 8000


def support_issue_request(args: Mapping[str, Any]) -> dict[str, str]:
    """Нормализовать аргументы обращения в поддержку для стабильного хэша."""
    return {'run_id': str(args.get('run_id') or '').strip()}


def support_issue_hash(request: Mapping[str, Any]) -> str:
    """Хэш запроса обращения: дедупликация предложения в рамках run."""
    canonical = json.dumps(dict(request), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def proposal_kind(proposal: Proposal) -> str:
    """Вид предложения: значение `evidence.kind` (создатель обязан его записать)."""
    return str((proposal.evidence or {}).get('kind') or 'mcp_tool')


def is_side_effect_proposal(proposal: Proposal) -> bool:
    """Подтверждение не мутирует пользовательские данные, а разрешает side effect после resume."""
    return proposal_kind(proposal) in SIDE_EFFECT_KINDS


class ProposalService:
    """Создание durable-предложений из tool call'ов, остановленных HITL."""

    def __init__(
        self,
        *,
        proposals: ProposalRepositoryPort,
        support: SupportProposalGatewayPort | None = None,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            proposals: Хранилище предложений.
            support: Построитель обращения в поддержку; без него инструмент
                `propose_support_issue` предложений не создаёт.
            clock: Источник времени.
            id_factory: Генератор `proposal_id`.
        """
        self._proposals = proposals
        self._support = support
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: f'prop_{uuid4().hex[:16]}')

    async def create_from_action(
        self,
        *,
        run_id: str,
        conversation_id: str,
        user_id: str,
        action: Mapping[str, Any],
        batch_id: str = '',
        action_index: int = 0,
        origin_subagent: str = '',
    ) -> Proposal | None:
        """Создать предложение по action request из interrupt (если инструмент поддерживается).

        Args:
            run_id: Запуск, в котором возникло прерывание.
            conversation_id: Пользовательский разговор.
            user_id: Владелец.
            action: Элемент `action_requests` из `HITLRequest`.
            batch_id: Идентификатор interrupt'а (один на набор `action_requests`).
            action_index: Позиция в `action_requests` (порядок решений при resume).
            origin_subagent: Имя субагента, внутри которого сработал write-инструмент;
                пусто, если прерывание пришло от родительского агента.

        Returns:
            Сохранённое предложение либо `None`, если инструмент не порождает
            предложение или черновик отклонён серверными проверками.

        Побочный эффект: создаёт и сохраняет durable-предложение в репозитории.
        """
        tool_name = str(action.get('name') or '')
        if tool_name == PROPOSE_SUPPORT_ISSUE_TOOL:
            return await self._create_support_issue_proposal(
                run_id=run_id,
                conversation_id=conversation_id,
                user_id=user_id,
                action=action,
                batch_id=batch_id,
                action_index=action_index,
                origin_subagent=origin_subagent,
            )
        if tool_name.startswith(MCP_TOOL_PREFIX):
            return await self._create_tool_proposal(
                run_id=run_id,
                conversation_id=conversation_id,
                user_id=user_id,
                action=action,
                batch_id=batch_id,
                action_index=action_index,
                origin_subagent=origin_subagent,
            )
        return None

    async def _create_support_issue_proposal(
        self,
        *,
        run_id: str,
        conversation_id: str,
        user_id: str,
        action: Mapping[str, Any],
        batch_id: str,
        action_index: int,
        origin_subagent: str,
    ) -> Proposal | None:
        """Создать карточку обращения в поддержку с серверным текстом issue.

        Модель передаёт только `run_id`; заголовок, тело и метка дедупликации
        строятся gateway по диагностике, поэтому произвольный текст из логов или
        ответа модели в issue не попадает.
        """
        if self._support is None:
            return None
        raw_args = action.get('args')
        args: dict[str, Any] = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        draft: ProposalDraftType | None = await self._support.build_support_issue(user_id=user_id, args=args)
        if draft is None:
            _log.warning('не удалось построить предложение обращения в поддержку')
            return None
        now = self._clock()
        proposal = Proposal(
            proposal_id=self._id_factory(),
            run_id=run_id,
            conversation_id=conversation_id,
            user_id=user_id,
            profile_id=user_id,
            section=SUPPORT_ISSUE_SECTION,
            before_text=draft.before_text,
            after_text=draft.after_text,
            rationale=draft.rationale,
            base_version=draft.base_version,
            proposal_hash=draft.proposal_hash,
            batch_id=batch_id,
            action_index=action_index,
            status=ProposalStatus.PENDING,
            tool_call_id=str(action.get('id') or '') or None,
            origin_subagent=origin_subagent,
            created_at=now,
            updated_at=now,
            evidence=dict(draft.evidence or {}),
        )
        created = await self._proposals.create(proposal)
        _log.info(
            'предложение обращения в поддержку создано',
            extra={
                'proposal_id': created.proposal_id,
                'run_id': run_id,
                'batch_id': batch_id,
            },
        )
        return created

    async def _create_tool_proposal(
        self,
        *,
        run_id: str,
        conversation_id: str,
        user_id: str,
        action: Mapping[str, Any],
        batch_id: str,
        action_index: int,
        origin_subagent: str,
    ) -> Proposal | None:
        """Создать карточку подтверждения вызова внешнего инструмента.

        Аргументы и результат MCP недоверенные: карточка показывает их как данные
        и не выполняет никаких мутаций. Решение уходит в `Command(resume=...)`.
        """
        tool_name = str(action.get('name') or '')
        raw_args = action.get('args')
        args: dict[str, Any] = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        rendered = json.dumps(args, ensure_ascii=False, indent=2, sort_keys=True)
        if len(rendered) > _MAX_TOOL_ARGS_CHARS:
            rendered = rendered[:_MAX_TOOL_ARGS_CHARS] + '\n…'
        digest = hashlib.sha256(
            json.dumps({'tool': tool_name, 'args': args}, ensure_ascii=False, sort_keys=True).encode('utf-8')
        ).hexdigest()
        now = self._clock()
        proposal = Proposal(
            proposal_id=self._id_factory(),
            run_id=run_id,
            conversation_id=conversation_id,
            user_id=user_id,
            profile_id=user_id,
            section='mcp_tool',
            before_text='',
            after_text=rendered,
            rationale=f'Вызов внешнего инструмента {tool_name}',
            base_version=0,
            proposal_hash=digest[:32],
            batch_id=batch_id,
            action_index=action_index,
            status=ProposalStatus.PENDING,
            tool_call_id=str(action.get('id') or '') or None,
            origin_subagent=origin_subagent,
            created_at=now,
            updated_at=now,
            evidence={
                'kind': 'mcp_tool',
                'tool': tool_name,
                'args_sha256': digest,
                'args_keys': sorted(str(key) for key in args),
            },
        )
        created = await self._proposals.create(proposal)
        _log.info(
            'предложение вызова MCP-инструмента создано',
            extra={
                'proposal_id': created.proposal_id,
                'run_id': run_id,
                'tool': tool_name,
                'batch_id': batch_id,
            },
        )
        return created


__all__ = [
    'MCP_TOOL_PREFIX',
    'PROPOSE_SUPPORT_ISSUE_TOOL',
    'SIDE_EFFECT_KINDS',
    'SUPPORT_ISSUE_SECTION',
    'ProposalService',
    'is_side_effect_proposal',
    'proposal_kind',
    'support_issue_hash',
    'support_issue_request',
]
