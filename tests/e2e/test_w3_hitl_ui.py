"""W3 HITL 2.0 E2E: причина отказа, квитанции, история и повторное решение 409.

Сценарии идут через реальную границу UI → PostgreSQL → fake worker → журнал
событий на общем стеке `stack` из `tests/e2e/conftest.py`. Платформенные
предложения — side-effect (`mcp_tool`), формы inline-правки текста нет.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import asyncpg
import pytest
from playwright.sync_api import expect, sync_playwright

from tests.e2e import test_reflex_worker_acceptance as e2e

if TYPE_CHECKING:
    import subprocess

pytestmark = pytest.mark.e2e


def _wait_run_terminal(run_id: str, *, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if e2e._run_last_status(run_id) == 'completed':
            return
        time.sleep(0.2)
    raise AssertionError(f'запуск {run_id} не завершился за {timeout:.0f} с')


def _seed_side_effect_proposal(*, kind: str = 'mcp_tool') -> tuple[str, str]:
    """Создать pending side-effect предложение владельца для проверки карточки."""
    suffix = uuid4().hex[:12]
    proposal_id = f'prop-side-{suffix}'
    run_id = f'run-side-{suffix}'
    conversation_id = f'conv-side-{suffix}'
    evidence = json.dumps({'kind': kind, 'tool': 'mcp__e2e__send_message'})

    async def _insert() -> None:
        connection = await asyncpg.connect(dsn=e2e._plain_dsn(), timeout=3.0)
        try:
            await connection.execute(
                """
                INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status)
                VALUES ($1, $2, $2, $3, 'assistant', 'awaiting_decision')
                """,
                run_id,
                conversation_id,
                e2e._E2E_USER,
            )
            await connection.execute(
                """
                INSERT INTO app.proposals (
                    proposal_id, run_id, conversation_id, user_id, profile_id, section,
                    before_text, after_text, rationale, base_version, proposal_hash, status, evidence
                )
                VALUES ($1, $2, $3, $4, $4, 'mcp_tool', '', $5, $6, 1, $7, 'pending', $8::jsonb)
                """,
                proposal_id,
                run_id,
                conversation_id,
                e2e._E2E_USER,
                '{"query": "e2e side effect arguments"}',
                'E2E: проверка side-effect карточки без редактирования.',
                f'hash-side-{suffix}',
                evidence,
            )
        finally:
            await connection.close()

    e2e._run_separate_loop(_insert)
    return proposal_id, run_id


def _delete_side_effect_proposal(proposal_id: str, run_id: str) -> None:
    async def _delete() -> None:
        connection = await asyncpg.connect(dsn=e2e._plain_dsn(), timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.proposals WHERE proposal_id = $1', proposal_id)
            await connection.execute('DELETE FROM app.runs WHERE run_id = $1', run_id)
        finally:
            await connection.close()

    e2e._run_separate_loop(_delete)


def _decision_count(proposal_id: str) -> int:
    return int(e2e._proposal_decisions(proposal_id))


def _decision_fields(proposal_id: str) -> dict[str, str]:
    async def _fetch() -> dict[str, str]:
        connection = await asyncpg.connect(dsn=e2e._plain_dsn(), timeout=3.0)
        try:
            row = await connection.fetchrow(
                """
                SELECT decision, comment, edited_after_text
                FROM app.decisions
                WHERE proposal_id = $1
                """,
                proposal_id,
            )
        finally:
            await connection.close()
        return {str(key): str(value) for key, value in dict(row).items()} if row is not None else {}

    return cast('dict[str, str]', e2e._run_separate_loop(_fetch))


def _open_hitl_card(page: Any, prompt: str) -> tuple[Any, dict[str, str], str]:
    """Создать HITL-паузу в чате и вернуть карточку, proposal и conversation_id."""
    e2e._nav(page, 'chat').click()
    e2e._send_message(page, prompt)
    expect(page.get_by_text('Требуется подтверждение', exact=True)).to_be_visible(timeout=60_000)
    dock = page.locator('[data-approvals="true"]')
    expect(dock).to_be_visible()
    card = dock.locator('.rt-Card').filter(has_text=e2e._HITL_TOOL)
    expect(card).to_be_visible()
    proposal = e2e._latest_proposal()
    assert proposal.get('proposal_id'), proposal
    conversation_id = e2e._current_conversation_id(page)
    assert conversation_id
    return card, proposal, conversation_id


def test_reject_with_reason_keeps_data_and_shows_reason(stack: subprocess.Popen[str]) -> None:
    """Отклонение с причиной сохраняет причину в решении/квитанции/истории."""
    del stack
    reason = 'E2E: действие не подтверждено фактами.'
    prompt = f'hitl: отклонение с причиной {int(time.time() * 1000)}'

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        # Arrange
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        card, proposal, conversation_id = _open_hitl_card(page, prompt)
        proposal_id = proposal['proposal_id']
        run_id = proposal['run_id']
        expect(card.get_by_text(e2e._HITL_ARG_VALUE, exact=False)).to_be_visible()
        expect(card.locator('[data-approval-action="edit"]')).to_have_count(0)

        # Act: раскрыть подтверждение отказа и указать причину.
        reject = card.locator('[data-approval-action="reject"]')
        expect(reject).to_be_visible()
        reject.click()
        panel = card.locator('[data-approval-reject="true"]')
        expect(panel).to_be_visible()
        page.wait_for_function(
            "() => document.activeElement?.getAttribute('data-approval-reject-input') === 'true'",
            timeout=5_000,
        )
        field = panel.locator('[data-approval-reject-input]')
        field.fill(reason)
        page.wait_for_timeout(300)
        panel.locator('[data-approval-action="reject-confirm"]').click()

        # Assert: причина в квитанции и решении, запуск продолжен.
        expect(page.locator('[data-approvals="true"]')).to_have_count(0, timeout=60_000)
        receipt = page.locator('[data-approval-receipt]').first
        expect(receipt).to_be_visible(timeout=60_000)
        expect(receipt).to_contain_text('отклонено')
        expect(receipt).to_contain_text(reason)
        expect(page.get_by_text('e2e-hitl: продолжение завершено: reject', exact=True)).to_be_visible(timeout=60_000)
        _wait_run_terminal(run_id)
        assert e2e._proposal_status_by_id(proposal_id) == 'rejected'
        fields = _decision_fields(proposal_id)
        assert fields['decision'] == 'reject'
        assert fields['comment'] == reason
        assert fields['edited_after_text'] == ''

        # Reload чата: причина остаётся в квитанции.
        page.goto(f'{e2e._BASE_URL}/chat/{conversation_id}', wait_until='domcontentloaded')
        receipt = page.locator('[data-approval-receipt]').first
        expect(receipt).to_be_visible(timeout=60_000)
        expect(receipt).to_contain_text(reason)

        # История и проверка показывают причину отказа.
        e2e._nav(page, 'history').click()
        expect(page.get_by_role('heading', name='История', exact=True)).to_be_visible()
        decisions = page.locator('[id="history-decisions"]')
        expect(decisions).to_contain_text('отклонено')
        expect(decisions).to_contain_text(reason)

        page.goto(f'{e2e._BASE_URL}/review/{proposal_id}', wait_until='domcontentloaded')
        decided = page.locator(f'[data-review-decided="{proposal_id}"]')
        expect(decided).to_be_visible(timeout=60_000)
        expect(decided).to_contain_text(reason)
        assert not console_errors, console_errors[:5]


def test_review_reject_with_reason_validates_limit_and_restores_focus(stack: subprocess.Popen[str]) -> None:
    """На `/review` причина отказа валидируется, фокус возвращается, решение сохраняется."""
    del stack
    reason = 'E2E review: действие не подтверждено.'
    prompt = f'hitl: отказ на проверке {int(time.time() * 1000)}'

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        # Arrange: HITL-предложение из чата и переход на адресуемую проверку.
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        _card, proposal, conversation_id = _open_hitl_card(page, prompt)
        proposal_id = proposal['proposal_id']
        run_id = proposal['run_id']
        page.goto(f'{e2e._BASE_URL}/review/{proposal_id}', wait_until='domcontentloaded')
        review = page.locator(f'[data-review="{proposal_id}"]')
        expect(review).to_be_visible(timeout=60_000)

        # Act/Assert: фокус в поле причины, отмена возвращает его на кнопку.
        reject = review.locator('[data-review-action="reject"]')
        reject.click()
        panel = review.locator('[data-approval-reject="true"]')
        expect(panel).to_be_visible()
        page.wait_for_function(
            "() => document.activeElement?.getAttribute('data-approval-reject-input') === 'true'",
            timeout=5_000,
        )
        panel.locator('[data-review-action="reject-cancel"]').click()
        expect(review.locator('[data-approval-reject="true"]')).to_have_count(0)
        page.wait_for_function(
            """(proposal_id) => {
                const active = document.activeElement;
                return !!active
                    && active.getAttribute('data-review-action') === 'reject'
                    && active.getAttribute('data-proposal') === proposal_id;
            }""",
            arg=proposal_id,
            timeout=5_000,
        )

        # Act/Assert: слишком длинная причина отклоняется локально и помечает поле.
        reject.click()
        panel = review.locator('[data-approval-reject="true"]')
        expect(panel).to_be_visible()
        field = panel.locator('[data-approval-reject-input]')
        field.fill('x' * 2001)
        panel.locator('[data-review-action="reject-confirm"]').click()
        expect(panel.locator('[role="alert"]')).to_be_visible()
        expect(field).to_have_attribute('aria-invalid', 'true')
        assert _decision_count(proposal_id) == 0

        # Act: корректная причина сохраняется решением reject и показывается на проверке.
        field.fill(reason)
        panel.locator('[data-review-action="reject-confirm"]').click()
        decided = page.locator(f'[data-review-decided="{proposal_id}"]')
        expect(decided).to_be_visible(timeout=60_000)
        expect(decided).to_contain_text(reason)
        _wait_run_terminal(run_id)
        page.goto(f'{e2e._BASE_URL}/chat/{conversation_id}', wait_until='domcontentloaded')
        expect(page.get_by_text('e2e-hitl: продолжение завершено: reject', exact=True)).to_be_visible(timeout=60_000)
        fields = _decision_fields(proposal_id)
        assert fields['decision'] == 'reject'
        assert fields['comment'] == reason
        assert e2e._proposal_status_by_id(proposal_id) == 'rejected'
        assert conversation_id
        assert not console_errors, console_errors[:5]


def test_side_effect_proposal_has_no_edit_action(stack: subprocess.Popen[str]) -> None:
    """Side-effect карточка (MCP-вызов) не предлагает редактирование текста."""
    del stack
    proposal_id, run_id = _seed_side_effect_proposal()
    try:
        with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
            # Arrange: /review с pending MCP-предложением владельца.
            page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
            e2e._login(page)
            page.goto(f'{e2e._BASE_URL}/review/{proposal_id}', wait_until='domcontentloaded')

            # Act / Assert: карточка есть, кнопки и формы правки нет.
            review = page.locator(f'[data-review="{proposal_id}"]')
            expect(review).to_be_visible(timeout=60_000)
            expect(review.locator('[data-review-action="approve"]')).to_be_visible()
            expect(review.locator('[data-review-action="reject"]')).to_be_visible()
            expect(review.locator('[data-review-action="edit"]')).to_have_count(0)
            expect(review.locator('[data-approval-edit="true"]')).to_have_count(0)
            expect(review).to_contain_text('mcp__e2e__send_message')
            assert _decision_count(proposal_id) == 0
            assert not console_errors, console_errors[:5]
    finally:
        _delete_side_effect_proposal(proposal_id, run_id)


def test_stale_review_after_decision_returns_409_without_second_mutation(
    stack: subprocess.Popen[str],
) -> None:
    """Устаревшая карточка на втором экране получает 409 и не принимает решение повторно."""
    del stack
    prompt = f'hitl: гонка решений {int(time.time() * 1000)}'

    with (
        sync_playwright() as playwright,
        e2e.open_two_pages(playwright) as (_browser, page_b, page_a, errors_b, errors_a),
    ):
        # Arrange: HITL-предложение создано в B, оба экрана открыли /review до решения.
        e2e._login_both((page_b, page_a))
        e2e._nav(page_b, 'chat').click()
        e2e._send_message(page_b, prompt)
        expect(page_b.get_by_text('Требуется подтверждение', exact=True)).to_be_visible(timeout=60_000)
        proposal = e2e._latest_proposal()
        proposal_id = proposal['proposal_id']
        run_id = proposal['run_id']
        review_url = f'{e2e._BASE_URL}/review/{proposal_id}'
        page_a.goto(review_url, wait_until='domcontentloaded')
        page_b.goto(review_url, wait_until='domcontentloaded')
        review_a = page_a.locator(f'[data-review="{proposal_id}"]')
        review_b = page_b.locator(f'[data-review="{proposal_id}"]')
        expect(review_a).to_be_visible(timeout=60_000)
        expect(review_b).to_be_visible(timeout=60_000)

        # Act: A подтверждает; B со stale-карточкой пытается подтвердить ещё раз.
        review_a.locator('[data-review-action="approve"]').click()
        expect(page_a.locator(f'[data-review-decided="{proposal_id}"]')).to_be_visible(timeout=60_000)
        _wait_run_terminal(run_id)
        review_b.locator('[data-review-action="approve"]').click()

        # Assert: B видит честный отказ и итог из истории, второй мутации нет.
        expect(page_b.get_by_text('Решение уже принято', exact=False).first).to_be_visible(timeout=60_000)
        decided_b = page_b.locator(f'[data-review-decided="{proposal_id}"]')
        expect(decided_b).to_be_visible(timeout=60_000)
        assert _decision_count(proposal_id) == 1
        fields = _decision_fields(proposal_id)
        assert fields['decision'] == 'approve'
        assert e2e._proposal_status_by_id(proposal_id) == 'approved'
        assert e2e._run_last_status(run_id) == 'completed'
        assert not errors_a, errors_a[:5]
        assert not errors_b, errors_b[:5]
