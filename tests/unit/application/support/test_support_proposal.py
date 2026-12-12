"""Черновик обращения: текст строит сервер, модель даёт только run_id."""

from __future__ import annotations

from typing import Any, cast

from src.application.support.diagnostics import RunDiagnostics
from src.bootstrap.support.proposals import SupportProposalGateway
from src.infrastructure.config.support import GithubSection, SupportConfig


class _Diagnostics:
    """Фейковая диагностика с одним запуском."""

    async def for_user(self, *, user_id: str, run_id: str = '', current_run_id: str = '') -> RunDiagnostics:
        assert user_id == 'usr_a'
        return RunDiagnostics(
            run_id=run_id or 'run-a',
            status='failed',
            agent_id='assistant',
            provider='ollama',
            model='qwen',
            duration_sec=3.0,
            error_code='provider_unavailable',
            error_message='Провайдер недоступен.',
            tool_starts={'search_product_docs': 1},
            tool_errors={'internal': 1},
        )


def _gateway() -> SupportProposalGateway:
    config = SupportConfig(
        github=GithubSection(enabled=True, repo='owner/repo', labels=('support', 'triage')),
    )
    return SupportProposalGateway(diagnostics=cast('Any', _Diagnostics()), config=config)


async def test_support_issue_body_is_server_built_and_marked() -> None:
    """Тело содержит метаданные и маркер, а не свободный текст модели."""
    draft = await _gateway().build_support_issue(user_id='usr_a', args={'run_id': 'run-a'})

    assert draft is not None
    assert draft.section == 'support_issue'
    assert draft.rationale.startswith('[failed]')
    assert '<!-- sisyphus-op:' in draft.after_text
    assert 'run-a' in draft.after_text
    assert 'provider_unavailable' in draft.after_text
    assert 'search_product_docs' in draft.after_text
    assert draft.evidence['kind'] == 'support_issue'
    assert draft.evidence['repo'] == 'owner/repo'
    assert draft.evidence['labels'] == ['support', 'triage']


async def test_support_issue_hash_is_stable_for_same_request() -> None:
    """Повтор того же `run_id` в запуске даёт тот же хэш предложения."""
    first = await _gateway().build_support_issue(user_id='usr_a', args={'run_id': 'run-a'})
    second = await _gateway().build_support_issue(user_id='usr_a', args={'run_id': 'run-a'})

    assert first is not None
    assert second is not None
    assert first.proposal_hash == second.proposal_hash
