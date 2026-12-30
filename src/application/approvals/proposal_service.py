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
from src.application.tool_events import split_mcp_tool
from src.domain.mcp import MCPToolRisk, classify_tool_risk

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.application.approvals.dto import ProposalDraft as ProposalDraftType
    from src.application.approvals.ports import ProposalRepositoryPort
    from src.application.support.ports import SupportProposalGatewayPort

# Прикладной слой не импортирует infrastructure: namespace `src.*` подключён в setup_logging.
_log = logging.getLogger(__name__)

#: Имя инструмента, готовящего обращение в поддержку после подтверждения.
PROPOSE_SUPPORT_ISSUE_TOOL = 'propose_support_issue'

#: Namespace пользовательских/админских MCP-инструментов.
MCP_TOOL_PREFIX = 'mcp__'

#: Порядок строгости риска MCP: при расхождении берётся более строгий класс.
_MCP_RISK_RANK: dict[str, int] = {
    MCPToolRisk.READ.value: 0,
    MCPToolRisk.WRITE.value: 1,
    MCPToolRisk.DESTRUCTIVE.value: 2,
}


def stricter_mcp_risk(left: str, right: str) -> str:
    """Выбрать более строгий класс риска MCP из двух известных значений."""
    return left if _MCP_RISK_RANK[left] >= _MCP_RISK_RANK[right] else right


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


#: Поля вердикта предварительного ревью, которые можно хранить в evidence.
_REVIEW_FIELDS: tuple[str, ...] = (
    'tool_call_id',
    'tool_name',
    'fingerprint',
    'reviewer',
    'verdict',
    'status',
    'revision',
    'max_revisions',
    'after_sha256',
)


def review_evidence(review: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Нормализовать запись вердикта ревью для `Proposal.evidence` без лишних полей."""
    if not isinstance(review, Mapping):
        return None
    normalized: dict[str, Any] = {}
    for key in _REVIEW_FIELDS:
        value = review.get(key)
        if value is None:
            continue
        if key in {'revision', 'max_revisions'}:
            if isinstance(value, int) and not isinstance(value, bool):
                normalized[key] = value
        else:
            text = str(value).strip()
            if text:
                normalized[key] = text
    for key in ('findings', 'evidence_refs'):
        raw = review.get(key)
        if isinstance(raw, (list, tuple)):
            normalized[key] = [str(item) for item in raw]
    return normalized or None


def evidence_with_review(evidence: Mapping[str, Any] | None, review: Mapping[str, Any] | None) -> dict[str, Any]:
    """Добавить вердикт предварительного ревью в evidence предложения."""
    merged = dict(evidence or {})
    normalized = review_evidence(review)
    if normalized is not None:
        merged['review'] = normalized
    return merged


def review_applies_to_text(evidence: Mapping[str, Any] | None, text: str) -> bool:
    """Проверить, относится ли сохранённый вердикт к текущему тексту правки.

    Вердикт ревьюера связан с отпечатком исходных аргументов и хэшем
    предложенного текста; пользовательская правка меняет текст и не наследует
    вердикт автоматически.
    """
    if not isinstance(evidence, Mapping):
        return False
    review = evidence.get('review')
    if not isinstance(review, Mapping):
        return False
    expected = review.get('after_sha256')
    if not isinstance(expected, str) or not expected:
        return False
    actual = hashlib.sha256(text.strip().encode('utf-8')).hexdigest()
    return actual == expected


class ProposalService:
    """Создание durable-предложений из tool call'ов, остановленных HITL."""

    def __init__(
        self,
        *,
        proposals: ProposalRepositoryPort,
        support: SupportProposalGatewayPort | None = None,
        mcp_risk_resolver: Callable[[str, str], Awaitable[str | None]] | None = None,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            proposals: Хранилище предложений.
            support: Построитель обращения в поддержку; без него инструмент
                `propose_support_issue` предложений не создаёт.
            mcp_risk_resolver: Резолвер риска MCP `(user_id, tool_name) -> risk | None`.
            clock: Источник времени.
            id_factory: Генератор `proposal_id`.
        """
        self._proposals = proposals
        self._support = support
        self._mcp_risk_resolver = mcp_risk_resolver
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
        review: Mapping[str, Any] | None = None,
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
            review: Вердикт предварительного ревью (или пометка о невыполненной
                проверке), связанный с действием по отпечатку аргументов.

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
                review=review,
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
                review=review,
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
        review: Mapping[str, Any] | None = None,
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
            evidence=evidence_with_review(draft.evidence, review),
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
        review: Mapping[str, Any] | None = None,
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
        risk = await self._resolve_mcp_risk(run_id=run_id, user_id=user_id, tool_name=tool_name)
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
            evidence=evidence_with_review(
                {
                    'kind': 'mcp_tool',
                    'tool': tool_name,
                    'risk': risk,
                    'args_sha256': digest,
                    'args_keys': sorted(str(key) for key in args),
                },
                review,
            ),
        )
        created = await self._proposals.create(proposal)
        _log.info(
            'предложение вызова MCP-инструмента создано',
            extra={
                'proposal_id': created.proposal_id,
                'run_id': run_id,
                'tool': tool_name,
                'risk': risk,
                'batch_id': batch_id,
            },
        )
        return created

    async def _resolve_mcp_risk(self, *, run_id: str, user_id: str, tool_name: str) -> str:
        """Определить риск MCP-инструмента для `evidence.risk` (fail-closed `unknown`)."""
        parts = split_mcp_tool(tool_name)
        if parts is None or self._mcp_risk_resolver is None:
            _log.warning('риск MCP-инструмента не определён', extra={'run_id': run_id, 'tool': tool_name})
            return 'unknown'
        try:
            stored = await self._mcp_risk_resolver(user_id, tool_name)
        except Exception as exc:  # noqa: BLE001 - сбой чтения реестра не ломает карточку (fail-closed)
            _log.warning(
                'ошибка чтения риска MCP-инструмента',
                extra={'run_id': run_id, 'tool': tool_name, 'error_type': type(exc).__name__},
            )
            return 'unknown'
        normalized = stored.strip().lower() if isinstance(stored, str) else ''
        if normalized not in _MCP_RISK_RANK:
            _log.warning('риск MCP-инструмента не найден в реестре', extra={'run_id': run_id, 'tool': tool_name})
            return 'unknown'
        by_name = classify_tool_risk(parts[1]).value
        return stricter_mcp_risk(normalized, by_name)


__all__ = [
    'MCP_TOOL_PREFIX',
    'PROPOSE_SUPPORT_ISSUE_TOOL',
    'SIDE_EFFECT_KINDS',
    'SUPPORT_ISSUE_SECTION',
    'ProposalService',
    'evidence_with_review',
    'is_side_effect_proposal',
    'proposal_kind',
    'review_applies_to_text',
    'review_evidence',
    'stricter_mcp_risk',
    'support_issue_hash',
    'support_issue_request',
]
