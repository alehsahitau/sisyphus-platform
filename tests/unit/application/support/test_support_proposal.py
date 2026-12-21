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


class _SensitiveDiagnostics:
    """Диагностика, чей свободный текст содержит email и телефон пользователя."""

    async def for_user(self, *, user_id: str, run_id: str = '', current_run_id: str = '') -> RunDiagnostics:
        assert user_id == 'usr_a'
        del current_run_id
        return RunDiagnostics(
            run_id=run_id or 'run-a',
            status='failed',
            agent_id='assistant',
            provider='ollama',
            model='qwen',
            error_code='internal',
            error_message='Не удалось сохранить: ivan.petrov@example.com, +7 999 000-00-00',
        )


async def test_support_issue_body_has_no_contacts_from_error_text() -> None:
    """Тело обращения не уносит email/телефон из свободного текста ошибки."""
    config = SupportConfig(
        github=GithubSection(enabled=True, repo='owner/repo', labels=('support',)),
    )
    gateway = SupportProposalGateway(
        diagnostics=cast('Any', _SensitiveDiagnostics()),
        config=config,
    )

    draft = await gateway.build_support_issue(
        user_id='usr_a',
        args={'run_id': 'run-a', 'email': 'ivan.petrov@example.com', 'phone': '+7 999 000-00-00'},
    )

    assert draft is not None
    body = str(draft.evidence['body'])
    for text in (draft.after_text, body, draft.rationale):
        assert 'ivan.petrov@example.com' not in text
        assert '+7 999 000-00-00' not in text
    assert '<EMAIL>' in draft.after_text
    assert '<PHONE>' in draft.after_text
    assert '<EMAIL>' in body
    assert '<PHONE>' in body
