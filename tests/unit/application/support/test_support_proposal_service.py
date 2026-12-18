"""ProposalService: поддержка создаёт side-effect предложение без diff документа."""

from __future__ import annotations

from typing import Any, cast

from src.application.approvals.dto import ProposalDraft
from src.application.approvals.proposal_service import (
    PROPOSE_SUPPORT_ISSUE_TOOL,
    SUPPORT_ISSUE_SECTION,
    ProposalService,
    is_side_effect_proposal,
)


class _Proposals:
    """Хранилище предложений в памяти."""

    def __init__(self) -> None:
        self.saved: list[Any] = []

    async def create(self, proposal: Any) -> Any:
        self.saved.append(proposal)
        return proposal


class _SupportGateway:
    """Фейковый серверный построитель обращения."""

    async def build_support_issue(self, *, user_id: str, args: Any) -> ProposalDraft:
        return ProposalDraft(
            section=SUPPORT_ISSUE_SECTION,
            before_text='',
            after_text='<!-- sisyphus-op:abc -->\nbody',
            rationale='[failed] agent: internal',
            base_version=0,
            proposal_hash='hash',
            evidence={'kind': 'support_issue', 'title': 't', 'body': 'b', 'labels': ['support']},
        )


async def test_support_issue_proposal_is_side_effect_without_document_diff() -> None:
    """Предложение обращения не содержит «было/стало» пользовательского документа."""
    proposals = _Proposals()
    service = ProposalService(
        proposals=cast('Any', proposals),
        support=cast('Any', _SupportGateway()),
    )

    proposal = await service.create_from_action(
        run_id='run-support',
        conversation_id='conv',
        user_id='usr_a',
        action={'id': 'call-1', 'name': PROPOSE_SUPPORT_ISSUE_TOOL, 'args': {'run_id': 'run-target'}},
        batch_id='batch',
        action_index=0,
    )

    assert proposal is not None
    assert proposal.section == SUPPORT_ISSUE_SECTION
    assert proposal.evidence['kind'] == 'support_issue'
    assert proposal.before_text == ''
    assert is_side_effect_proposal(proposal) is True
    assert proposals.saved == [proposal]
