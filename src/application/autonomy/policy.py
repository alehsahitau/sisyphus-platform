"""Детерминированная политика P0 и allowlist не-P0 для автономии.

Политика не вызывает модель и не доверяет клиенту: всё, что не входит в явный
allowlist MCP read/write, получает `P0` и жёсткий HITL. Обращения в поддержку,
destructive/неизвестные MCP и незнакомые виды всегда P0.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from src.application.approvals.proposal_service import MCP_TOOL_PREFIX, SUPPORT_ISSUE_SECTION
from src.domain.autonomy import AutonomyPriority
from src.domain.mcp import MCPToolRisk, classify_tool_risk

__all__ = [
    'AutonomyPolicyDecision',
    'autonomy_policy_for_proposal',
    'evaluate_autonomy_policy',
    'is_autonomy_eligible',
]

#: Семейство действия для выбора режима и порога.
FAMILY_LOCAL = 'local'
FAMILY_MCP = 'mcp'
FAMILY_OTHER = 'other'

#: Единственный вид предложения в allowlist не-P0.
_MCP_KIND = 'mcp_tool'
_ALLOWED_MCP_RISKS: frozenset[str] = frozenset({MCPToolRisk.READ.value, MCPToolRisk.WRITE.value})


@dataclass(frozen=True, slots=True)
class AutonomyPolicyDecision:
    """Результат детерминированной классификации предложения.

    Attributes:
        priority: `p0` (только человек) или `non_p0` (кандидат на авто-резолв).
        eligible: Входит ли действие в явный allowlist не-P0.
        kind: Нормализованный вид предложения.
        family: `mcp` или `other`; `local` зарезервирован под будущие локальные виды.
        risk: Риск-класс (`read`, `write`, `destructive`, `unknown`).
        reason: Машиночитаемая причина решения без контента.
    """

    priority: AutonomyPriority
    eligible: bool
    kind: str
    family: str
    risk: str = ''
    reason: str = ''


def is_autonomy_eligible(decision: AutonomyPolicyDecision) -> bool:
    """Разрешает ли политика авто-резолв этого действия (не-P0 и allowlist)."""
    return decision.eligible and decision.priority is AutonomyPriority.NON_P0


def evaluate_autonomy_policy(
    *,
    proposal_kind: str,
    section: str,
    evidence: Mapping[str, object] | None = None,
    tool_name: str = '',
) -> AutonomyPolicyDecision:
    """Классифицировать предложение в P0/non-P0 по простым полям без БД и модели."""
    kind = (proposal_kind or '').strip().lower()
    section_norm = (section or '').strip().lower()
    fields = evidence if isinstance(evidence, Mapping) else {}
    tool = (tool_name or str(fields.get('tool') or '')).strip()

    if SUPPORT_ISSUE_SECTION in (kind, section_norm):
        return _p0(kind or SUPPORT_ISSUE_SECTION, FAMILY_OTHER, 'support_issue')
    if _MCP_KIND in (kind, section_norm):
        return _evaluate_mcp(kind=kind, section=section_norm, tool=tool, evidence=fields)
    reason = 'unknown_section' if section_norm else 'unknown_kind'
    return _p0(kind, FAMILY_OTHER, reason)


def autonomy_policy_for_proposal(
    *, proposal_kind: str, section: str, evidence: Mapping[str, object] | None
) -> AutonomyPolicyDecision:
    """Классифицировать proposal по его виду/секции/evidence без импорта DTO."""
    tool = ''
    if isinstance(evidence, Mapping):
        tool = str(evidence.get('tool') or '')
    return evaluate_autonomy_policy(
        proposal_kind=proposal_kind,
        section=section,
        evidence=evidence,
        tool_name=tool,
    )


def _evaluate_mcp(
    *,
    kind: str,
    section: str,
    tool: str,
    evidence: Mapping[str, object],
) -> AutonomyPolicyDecision:
    """Проверить MCP-вызов: только `mcp__...` с определённым read/write риском."""
    if kind != _MCP_KIND or section != _MCP_KIND:
        return _p0(kind or _MCP_KIND, FAMILY_OTHER, 'mcp_metadata_mismatch')
    if not tool.startswith(MCP_TOOL_PREFIX) or not tool[len(MCP_TOOL_PREFIX) :].strip():
        return _p0(_MCP_KIND, FAMILY_OTHER, 'mcp_unknown_tool')
    risk = _mcp_risk(tool, evidence)
    if risk == MCPToolRisk.DESTRUCTIVE.value:
        return _p0(_MCP_KIND, FAMILY_MCP, 'mcp_destructive', risk=risk)
    if risk not in _ALLOWED_MCP_RISKS:
        return _p0(_MCP_KIND, FAMILY_MCP, 'mcp_unknown_risk', risk=risk or 'unknown')
    return AutonomyPolicyDecision(
        priority=AutonomyPriority.NON_P0,
        eligible=True,
        kind=_MCP_KIND,
        family=FAMILY_MCP,
        risk=risk,
        reason='mcp_tool_safe',
    )


def _mcp_risk(tool: str, evidence: Mapping[str, object]) -> str:
    """Определить риск MCP: явный evidence важнее эвристики по имени инструмента."""
    raw = evidence.get('risk')
    if raw is not None:
        if not isinstance(raw, str):
            return 'unknown'
        normalized = raw.strip().lower()
        if normalized in {'read', 'write', 'destructive'}:
            return normalized
        return 'unknown'
    try:
        return classify_tool_risk(tool).value
    except Exception:  # noqa: BLE001 - неопределимый риск трактуется как P0
        return 'unknown'


def _p0(kind: str, family: str, reason: str, *, risk: str = '') -> AutonomyPolicyDecision:
    """Собрать fail-closed P0-решение."""
    return AutonomyPolicyDecision(
        priority=AutonomyPriority.P0,
        eligible=False,
        kind=kind,
        family=family,
        risk=risk,
        reason=reason,
    )
