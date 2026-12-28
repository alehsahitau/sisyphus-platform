"""W1 E2E: Decision Inbox, контекстная поддержка, черновики и квитанция.

Сценарии идут через реальную границу UI → PostgreSQL → fake worker → журнал
событий на общем стеке `stack` из `tests/e2e/conftest.py`.
"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any, cast

import asyncpg
import pytest
from playwright.sync_api import expect, sync_playwright

from tests.e2e import test_reflex_worker_acceptance as e2e

if TYPE_CHECKING:
    import subprocess

pytestmark = pytest.mark.e2e


def _fetch_one(sql: str, *args: Any) -> dict[str, Any]:
    """Один SELECT по БД E2E-пользователя вне потока Playwright."""

    async def _run() -> dict[str, Any]:
        connection = await asyncpg.connect(dsn=e2e._plain_dsn(), timeout=3.0)
        try:
            row = await connection.fetchrow(sql, *args)
        finally:
            await connection.close()
        return dict(row) if row is not None else {}

    return cast('dict[str, Any]', e2e._run_separate_loop(_run))


def _latest_run_for_user() -> dict[str, str]:
    row = _fetch_one(
        """
        SELECT run_id, conversation_id, status
        FROM app.runs
        WHERE user_id = $1
        ORDER BY created_at DESC, run_id DESC
        LIMIT 1
        """,
        e2e._E2E_USER,
    )
    return {str(key): str(value) for key, value in row.items()}


def _wait_run_terminal(run_id: str, *, timeout: float = 60.0) -> None:
    """Дождаться терминала запуска в БД перед переходом на другой экран."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if e2e._run_last_status(run_id) == 'completed':
            return
        time.sleep(0.2)
    raise AssertionError(f'запуск {run_id} не завершился за {timeout:.0f} с')


def _open_conversation_from_history(page: Any, conversation_id: str) -> None:
    """Открыть разговор из шторки истории SPA-ссылкой, не перезагружая страницу."""
    page.locator('[data-history-trigger]').click()
    link = page.locator(f'[data-chat-history] [data-conversation="{conversation_id}"]')
    expect(link).to_be_visible()
    link.click()
    expect(page).to_have_url(re.compile(rf'{re.escape(e2e._BASE_URL)}/chat/{re.escape(conversation_id)}$'))


def test_today_pending_row_enriched_and_resolved_from_review(  # noqa: PLR0915 - линейный сценарий
    stack: subprocess.Popen[str],
) -> None:
    """Decision Inbox показывает контекст решения, уважает владельца и закрывается решением."""
    del stack
    foreign_proposal, foreign_run = e2e._seed_foreign_pending_proposal()
    try:
        with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
            # Arrange: HITL-предложение владельца и чужое pending-предложение в БД.
            page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
            e2e._login(page)
            e2e._open_chat(page)
            e2e._send_message(page, f'hitl: decision inbox {int(time.time() * 1000)}')
            expect(page.get_by_text('Требуется подтверждение', exact=True)).to_be_visible(timeout=60_000)
            proposal = e2e._latest_proposal()
            proposal_id = proposal['proposal_id']
            conversation_id = e2e._current_conversation_id(page)
            assert conversation_id

            # Act: «Сегодня» читает обогащённые pending-строки только владельца.
            e2e._nav(page, 'today').click()
            expect(page.get_by_role('heading', name='Сегодня', exact=True)).to_be_visible()
            row = page.locator('[data-today="queue"] [data-continue="proposal"]')
            expect(row).to_have_count(1)
            expect(row).to_have_attribute('data-proposal', proposal_id)
            expect(row).to_have_attribute('data-pending-kind', 'mcp_tool')
            expect(row).to_contain_text('внешний инструмент')
            expect(row).to_contain_text(e2e._HITL_TOOL)
            expect(row).to_contain_text(f'Вызов внешнего инструмента {e2e._HITL_TOOL}')
            expect(page.locator(f'[data-proposal="{foreign_proposal}"]')).to_have_count(0)
            source_link = page.locator(f'[data-today="queue"] [data-pending-conversation="{conversation_id}"]')
            expect(source_link).to_be_visible()
            expect(source_link).to_have_attribute('href', f'/chat/{conversation_id}')
            badge = page.locator('[data-nav="today"]').locator('.rt-Badge')
            expect(badge).to_have_count(1)
            expect(badge).to_have_text('1')

            # Новые поля строки не дают горизонтального overflow на узком и широком экране.
            for width in (375, 1024, 1440):
                page.set_viewport_size({'width': width, 'height': 900})
                e2e._assert_no_horizontal_overflow(page, where=f'сегодня/очередь решений@{width}')
                expect(row).to_be_visible()
            page.set_viewport_size({'width': 1280, 'height': 720})

            # Act: переход в проверку и подтверждение.
            row.click()
            expect(page).to_have_url(f'{e2e._BASE_URL}/review/{proposal_id}', timeout=30_000)
            review = page.locator(f'[data-review="{proposal_id}"]')
            expect(review).to_be_visible(timeout=30_000)
            review.locator('[data-review-action="approve"]').click()
            expect(page.locator(f'[data-review-decided="{proposal_id}"]')).to_be_visible(timeout=60_000)
            run_id = proposal['run_id']
            _wait_run_terminal(run_id)

            # Assert: pending исчез, счётчик рейла очищен, история решения доступна.
            e2e._nav(page, 'today').click()
            expect(page.get_by_role('heading', name='Сегодня', exact=True)).to_be_visible()
            expect(page.locator('[data-today="queue"] [data-continue="proposal"]')).to_have_count(0)
            expect(page.locator('[data-nav="today"]').locator('.rt-Badge')).to_have_count(0)
            e2e._nav(page, 'history').click()
            expect(page.get_by_role('heading', name='История', exact=True)).to_be_visible()
            expect(page.locator('[id="history-decisions"]').get_by_text('внешний инструмент').first).to_be_visible()
            expect(page.locator('[id="history-decisions"]').get_by_text('подтверждено').first).to_be_visible()
            assert not console_errors, console_errors[:5]
    finally:
        e2e._delete_foreign_proposal(foreign_proposal, foreign_run)


def test_history_sidebar_geometry_and_drawer_focus(stack: subprocess.Popen[str]) -> None:
    """Колонка истории появляется от 105em; шторка адаптивна и возвращает фокус."""
    del stack
    prompt = f'история геометрия {int(time.time())}'

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)
        e2e._send_message(page, prompt)
        expect(page.get_by_text(f'e2e-ответ: {prompt}', exact=False)).to_be_visible(timeout=60_000)
        sidebar = page.locator('[data-chat-history-column]')
        trigger = page.locator('[data-history-trigger]')

        for width, height in ((375, 812), (1024, 768), (1440, 900)):
            page.set_viewport_size({'width': width, 'height': height})
            expect(sidebar).to_be_hidden()
            trigger.click()
            drawer = page.locator('[data-chat-history]')
            expect(drawer).to_be_visible()
            expect(drawer.locator('[role="navigation"]')).to_be_visible()
            e2e._assert_no_horizontal_overflow(page, where=f'история@{width}')
            page.wait_for_function(
                """(width) => {
                    const el = document.querySelector('[data-chat-history]');
                    if (!el) return false;
                    const rect = el.getBoundingClientRect();
                    return rect.left >= -1 && rect.right <= width + 1 && el.scrollWidth <= el.clientWidth + 1;
                }""",
                arg=width,
                timeout=5_000,
            )
            metrics = drawer.evaluate(
                """el => {
                    const rect = el.getBoundingClientRect();
                    return { left: rect.left, right: rect.right, scrollWidth: el.scrollWidth, clientWidth: el.clientWidth };
                }"""
            )
            assert metrics['left'] >= -1, (width, metrics)
            assert metrics['right'] <= width + 1, (width, metrics)
            assert metrics['scrollWidth'] <= metrics['clientWidth'] + 1, (width, metrics)
            page.keyboard.press('Escape')
            expect(drawer).to_have_count(0)
            page.wait_for_function(
                "() => document.activeElement?.getAttribute('data-history-trigger') === 'true'",
                timeout=5_000,
            )

        page.set_viewport_size({'width': 1680, 'height': 900})
        expect(sidebar).to_be_visible()
        expect(sidebar).to_have_attribute('role', 'navigation')
        assert not console_errors, console_errors[:5]


def test_failed_outcome_offers_support_report_without_sending(stack: subprocess.Popen[str]) -> None:
    """Failed-исход открывает поддержку с prefill run_id/кода/маршрута и не шлёт ход."""
    del stack
    prompt = f'fail: поддержка {int(time.time())}'
    main_draft = 'черновик основного чата'

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        # Arrange: failed-исход и черновик основного чата.
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)
        e2e._send_message(page, prompt)
        terminal = page.locator('[data-terminal-status="failed"]').first
        expect(terminal).to_be_visible(timeout=60_000)
        run_id = terminal.get_attribute('data-run-id')
        assert run_id
        conversation_id = e2e._current_conversation_id(page)
        assert conversation_id
        e2e._fill_composer(page, main_draft)
        action = terminal.locator('[data-action="report-problem"]')
        expect(action).to_be_visible()

        # Act: контекстный вход в поддержку.
        action.click()
        widget = page.locator('[data-support-widget]')
        expect(widget).to_be_visible(timeout=30_000)
        support_input = widget.locator('[data-chat-input]')
        expect(support_input).to_be_visible()
        draft = support_input.input_value()
        assert run_id in draft
        assert 'ошибка' in draft
        assert f'/chat/{conversation_id}' in draft
        assert prompt not in draft

        # Assert: автозапуска и отправки нет, основной черновик не сброшен.
        expect(widget.locator('[data-mode="welcome"]')).to_be_visible()
        expect(widget.locator('[data-message="user"]')).to_have_count(0)
        main_input = page.locator('[data-chat-panel] [data-chat-input]')
        expect(main_input).to_have_value(main_draft)

        page.set_viewport_size({'width': 375, 'height': 820})
        e2e._assert_no_horizontal_overflow(page, where='поддержка из failed')
        box = widget.bounding_box()
        assert box is not None
        assert box['x'] >= -0.5, box
        assert box['x'] + box['width'] <= 375.5, box
        assert not console_errors, console_errors[:5]


def test_degraded_outcome_offers_support_report(stack: subprocess.Popen[str]) -> None:
    """Degraded-исход даёт вход в поддержку с prefill и честным статусом."""
    del stack
    prompt = f'degraded: поддержка {int(time.time())}'

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        # Arrange
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)
        e2e._send_message(page, prompt)
        expect(page.get_by_text(f'e2e-degraded-ответ: {prompt}', exact=False)).to_be_visible(timeout=60_000)
        expect(page.locator('[data-terminal-status]')).to_have_count(0)
        run = _latest_run_for_user()
        assert run['status'] == 'degraded', run
        action = page.locator('[data-action="report-problem"]').first
        expect(action).to_be_visible(timeout=30_000)
        expect(action).to_have_attribute('data-run-id', run['run_id'])

        # Act
        action.click()
        widget = page.locator('[data-support-widget]')
        expect(widget).to_be_visible(timeout=30_000)
        support_draft = widget.locator('[data-chat-input]').input_value()
        assert run['run_id'] in support_draft
        assert 'с ограничениями' in support_draft
        assert 'Ответ неполный' in support_draft
        assert f'/chat/{run["conversation_id"]}' in support_draft
        assert prompt not in support_draft

        # Assert: ни автозапуска, ни сообщений в поддержке.
        expect(widget.locator('[data-message="user"]')).to_have_count(0)
        expect(page.locator('[data-chat-panel] [data-message="user"]')).to_have_count(1)
        assert not console_errors, console_errors[:5]


def test_drafts_are_per_conversation_and_sections_keep_current(
    stack: subprocess.Popen[str],
) -> None:
    """A→B→A: черновики не переезжают, переживают разделы и очищаются отправкой/новым чатом."""
    del stack
    prompt_a = f'первый разговор {int(time.time())}'
    prompt_b = f'второй разговор {int(time.time())}'
    draft_a = 'черновик разговора A'
    draft_b = 'черновик разговора B'

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        # Arrange: два сохранённых разговора.
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)
        e2e._send_message(page, prompt_a)
        expect(page.get_by_text(f'e2e-ответ: {prompt_a}', exact=False)).to_be_visible(timeout=60_000)
        conversation_a = e2e._current_conversation_id(page)
        assert conversation_a
        page.locator('[data-action="new-chat"]').click()
        expect(page).to_have_url(f'{e2e._BASE_URL}/chat')
        e2e._send_message(page, prompt_b)
        expect(page.get_by_text(f'e2e-ответ: {prompt_b}', exact=False)).to_be_visible(timeout=60_000)
        conversation_b = e2e._current_conversation_id(page)
        assert conversation_b
        assert conversation_b != conversation_a

        # Act/Assert: черновик B не переезжает в A и возвращается обратно.
        e2e._fill_composer(page, draft_b)
        _open_conversation_from_history(page, conversation_a)
        expect(e2e._composer(page)).to_have_value('')
        e2e._fill_composer(page, draft_a)
        _open_conversation_from_history(page, conversation_b)
        expect(e2e._composer(page)).to_have_value(draft_b)
        _open_conversation_from_history(page, conversation_a)
        expect(e2e._composer(page)).to_have_value(draft_a)

        # Переключение раздела не теряет черновик текущего разговора.
        e2e._nav(page, 'today').click()
        expect(page.get_by_role('heading', name='Сегодня', exact=True)).to_be_visible()
        e2e._nav(page, 'chat').click()
        expect(page.locator('[data-chat-panel] [data-chat-input]')).to_have_value(draft_a)

        # Новый чат начинается с чистого поля, черновик A остаётся у своего разговора.
        page.locator('[data-action="new-chat"]').click()
        expect(page).to_have_url(f'{e2e._BASE_URL}/chat')
        expect(e2e._composer(page)).to_have_value('')
        e2e._fill_composer(page, 'черновик нового чата')
        _open_conversation_from_history(page, conversation_a)
        expect(e2e._composer(page)).to_have_value(draft_a)
        page.locator('[data-action="new-chat"]').click()
        expect(e2e._composer(page)).to_have_value('')

        # Отправка очищает черновик своего разговора, а не только поле.
        _open_conversation_from_history(page, conversation_b)
        expect(e2e._composer(page)).to_have_value(draft_b)
        e2e._composer(page).press('Enter')
        expect(page.get_by_text(f'e2e-ответ: {draft_b}', exact=False)).to_be_visible(timeout=60_000)
        expect(e2e._composer(page)).to_have_value('')
        _open_conversation_from_history(page, conversation_a)
        _open_conversation_from_history(page, conversation_b)
        expect(e2e._composer(page)).to_have_value('')
        assert not console_errors, console_errors[:5]


def test_review_back_to_chat_restores_receipt_over_spa(stack: subprocess.Popen[str]) -> None:
    """SPA-возврат из /review после решения восстанавливает квитанцию HITL в ленте."""
    del stack

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        # Arrange: пауза HITL в чате, переход в проверку по SPA-ссылке.
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)
        e2e._send_message(page, f'hitl: возврат квитанции {int(time.time() * 1000)}')
        expect(page.get_by_text('Требуется подтверждение', exact=True)).to_be_visible(timeout=60_000)
        dock = page.locator('[data-approvals="true"]')
        review_link = dock.locator('[data-action="open-review"]')
        proposal_id = review_link.get_attribute('data-proposal')
        assert proposal_id
        conversation_id = e2e._current_conversation_id(page)
        assert conversation_id
        proposal = e2e._latest_proposal()
        run_id = proposal['run_id']

        review_link.click()
        expect(page).to_have_url(f'{e2e._BASE_URL}/review/{proposal_id}', timeout=30_000)
        review = page.locator(f'[data-review="{proposal_id}"]')
        expect(review).to_be_visible(timeout=30_000)
        review.locator('[data-review-action="approve"]').click()
        expect(page.locator(f'[data-review-decided="{proposal_id}"]')).to_be_visible(timeout=60_000)
        _wait_run_terminal(run_id)
        page.evaluate("window.__sisyphusLiveMarker = 'kept'")

        # Act: возврат в тот же разговор SPA-ссылкой «Открыть разговор».
        page.get_by_role('link', name='Открыть разговор', exact=True).click()
        expect(page).to_have_url(f'{e2e._BASE_URL}/chat/{conversation_id}', timeout=30_000)
        assert page.evaluate('window.__sisyphusLiveMarker') == 'kept'

        # Assert: квитанция и финальный ответ восстановлены из журнала.
        expect(page.locator('[data-approval-receipt]').first).to_be_visible(timeout=30_000)
        expect(page.locator('[data-approval-receipt]').filter(has_text='подтверждено').first).to_be_visible(
            timeout=30_000
        )
        expect(page.get_by_text('e2e-hitl: продолжение завершено: approve', exact=True)).to_be_visible(timeout=60_000)
        assert not console_errors, console_errors[:5]
