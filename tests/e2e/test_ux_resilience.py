"""E2E-устойчивость UX: деградация, конфликт версии, обрыв связи, скролл, HITL, очередь.

Сценарии проходят реальную границу UI → PostgreSQL → fake worker → журнал
событий. Браузер запускается Playwright, стек поднимается общей фикстурой
`stack` из `tests/e2e/conftest.py` (один порт 8913 на сессию).
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, cast

import asyncpg
import pytest
from playwright.sync_api import expect, sync_playwright

from tests.e2e import test_reflex_worker_acceptance as e2e

if TYPE_CHECKING:
    import subprocess

pytestmark = pytest.mark.e2e

#: Захват WebSocket в странице: `context.set_offline` Playwright не гарантирует
#: закрытие Socket.IO, поэтому обрыв делается явным `WebSocket.close()`.
_WS_CAPTURE_SCRIPT = """
(() => {
  const NativeWebSocket = window.WebSocket;
  window.__sisSockets = [];
  window.__sisOffline = false;
  function CapturingWebSocket(...args) {
    if (window.__sisOffline) {
      throw new Error('e2e websocket offline');
    }
    const socket = new NativeWebSocket(...args);
    window.__sisSockets.push(socket);
    return socket;
  }
  CapturingWebSocket.prototype = NativeWebSocket.prototype;
  for (const key of ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED']) {
    if (key in NativeWebSocket) CapturingWebSocket[key] = NativeWebSocket[key];
  }
  window.WebSocket = CapturingWebSocket;
})();
"""


def _fetch_one(sql: str, *args: Any) -> dict[str, Any] | None:
    """Один запрос в отдельном потоке: Playwright держит свой event loop."""

    async def _fetch() -> dict[str, Any] | None:
        connection = await asyncpg.connect(dsn=e2e._plain_dsn(), timeout=3.0)
        try:
            row = await connection.fetchrow(sql, *args)
        finally:
            await connection.close()
        return dict(row) if row is not None else None

    return cast('dict[str, Any] | None', e2e._run_separate_loop(_fetch))


def _execute(sql: str, *args: Any) -> None:
    """Выполнить запись в БД E2E-пользователя вне потока Playwright."""

    async def _write() -> None:
        connection = await asyncpg.connect(dsn=e2e._plain_dsn(), timeout=3.0)
        try:
            await connection.execute(sql, *args)
        finally:
            await connection.close()

    e2e._run_separate_loop(_write)


def _latest_run() -> dict[str, str]:
    """Последний запуск E2E-пользователя: id и статус из `app.runs`."""
    row = _fetch_one(
        """
        SELECT run_id, status
        FROM app.runs
        WHERE user_id = $1
        ORDER BY created_at DESC, run_id DESC
        LIMIT 1
        """,
        e2e._E2E_USER,
    )
    return {str(key): str(value) for key, value in (row or {}).items()}


def _run_terminal_statuses(run_id: str) -> list[str]:
    """Все значения `status` из `run.terminal` журнала запуска по порядку."""
    row = _fetch_one(
        """
        SELECT COALESCE(array_agg(payload->>'status' ORDER BY seq), ARRAY[]::text[]) AS statuses
        FROM app.run_events
        WHERE run_id = $1 AND kind = 'run.terminal'
        """,
        run_id,
    )
    statuses = (row or {}).get('statuses') or []
    return [str(item) for item in statuses]


def _run_status_payloads(run_id: str) -> list[dict[str, Any]]:
    """Payload'ы событий `run.status` запуска."""

    async def _fetch() -> list[dict[str, Any]]:
        connection = await asyncpg.connect(dsn=e2e._plain_dsn(), timeout=3.0)
        try:
            rows = await connection.fetch(
                """
                SELECT payload::text AS payload
                FROM app.run_events
                WHERE run_id = $1 AND kind = 'run.status'
                ORDER BY seq
                """,
                run_id,
            )
        finally:
            await connection.close()
        return [json.loads(row['payload']) for row in rows]

    return cast('list[dict[str, Any]]', e2e._run_separate_loop(_fetch))


def _run_queue_rows(run_id: str) -> list[dict[str, str]]:
    """Строки очереди запуска: состояние и сохранённый текст."""
    row = _fetch_one(
        """
        SELECT COALESCE(
            json_agg(json_build_object('state', state, 'content', content) ORDER BY seq),
            '[]'::json
        ) AS rows
        FROM app.run_messages
        WHERE run_id = $1
        """,
        run_id,
    )
    raw = (row or {}).get('rows') or []
    if isinstance(raw, str):
        raw = json.loads(raw)
    return [{str(key): str(value) for key, value in item.items()} for item in raw]


def _run_message_count(run_id: str, role: str) -> int:
    """Число сообщений истории указанного запуска и роли."""
    row = _fetch_one(
        """
        SELECT count(*) AS n
        FROM app.messages
        WHERE run_id = $1 AND role = $2
        """,
        run_id,
        role,
    )
    return int((row or {}).get('n') or 0)


def test_degraded_run_stays_degraded_before_and_after_reload(stack: subprocess.Popen[str]) -> None:
    """Деградация показывается честно до и после reload, без зелёного успеха."""
    del stack
    prompt = f'degraded: проверка деградации {int(time.time())}'
    answer = f'e2e-degraded-ответ: {prompt}'
    notice_text = 'Ответ неполный: исчерпан бюджет токенов.'

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        # Arrange
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)

        # Act
        e2e._send_message(page, prompt)
        expect(page.get_by_text(answer, exact=False)).to_be_visible(timeout=60_000)

        # Assert: статус и причина честные, inline-исхода нет, есть notice.
        badge = page.locator('[data-status-badge]')
        expect(badge).to_contain_text('с ограничениями')
        expect(badge).not_to_contain_text('завершён')
        expect(page.locator('[data-notice="info"]').filter(has_text=notice_text)).to_be_visible()
        expect(page.locator('[data-terminal-status]')).to_have_count(0)
        run = _latest_run()
        assert run['status'] == 'degraded', run
        conversation_id = e2e._current_conversation_id(page)
        assert conversation_id
        assert _run_terminal_statuses(run['run_id']) == ['degraded']

        page.reload(wait_until='domcontentloaded')

        # Assert: reload восстановил деградацию из durable-записей, а не успех.
        expect(page).to_have_url(f'{e2e._BASE_URL}/chat/{conversation_id}')
        expect(page.get_by_text(answer, exact=False)).to_be_visible(timeout=60_000)
        expect(page.locator('[data-status-badge]')).to_contain_text('с ограничениями')
        expect(page.locator('[data-notice="info"]').filter(has_text=notice_text)).to_be_visible()
        expect(page.locator('[data-terminal-status]')).to_have_count(0)
        assert _latest_run()['status'] == 'degraded'
        assert not console_errors, console_errors[:5]


def test_offline_reconnect_does_not_invent_failed_or_duplicates(stack: subprocess.Popen[str]) -> None:
    """Обрыв WebSocket и reconnect: запуск не подменяется ошибкой и не дублируется."""
    del stack
    prompt = f'slow: обрыв и reconnect {int(time.time())}'
    answer = f'e2e-ответ: {prompt}'

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, context, page, _console_errors):
        # Arrange: страница с захватом WebSocket, живой поток и частичный ответ.
        context.add_init_script(_WS_CAPTURE_SCRIPT)
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)
        e2e._send_message(page, prompt)
        expect(page.get_by_text('работа ещё идёт', exact=False)).to_be_visible(timeout=60_000)
        expect(page.locator('[data-status-badge]')).to_contain_text('выполняется')
        conversation_id = e2e._current_conversation_id(page)
        assert conversation_id
        assert page.evaluate('() => (window.__sisSockets || []).length') >= 1

        # Act: реальный обрыв транспорта и запрет переподключения на время паузы.
        page.evaluate(
            """() => {
                window.__sisOffline = true;
                for (const socket of window.__sisSockets) {
                    try { socket.close(); } catch (error) {}
                }
            }"""
        )
        page.wait_for_timeout(3500)

        # Assert: пока связи нет, запуск остаётся running, ложных исходов нет.
        run = _latest_run()
        assert run['status'] == 'running', run
        expect(page.locator('[data-terminal-status="failed"]')).to_have_count(0)
        expect(page.locator('[data-terminal-status="interrupted"]')).to_have_count(0)
        assert _run_terminal_statuses(run['run_id']) == []

        # Reconnect: транспорт разрешён, страница возвращается тем же адресом.
        page.evaluate('() => { window.__sisOffline = false; }')
        page.reload(wait_until='domcontentloaded')
        expect(page).to_have_url(f'{e2e._BASE_URL}/chat/{conversation_id}')
        expect(page.get_by_text(answer, exact=False)).to_be_visible(timeout=60_000)

        # Assert: финальный статус подтверждён, сообщения и терминал не задвоены.
        expect(page.locator('[data-status-badge]')).to_contain_text('завершён')
        expect(page.locator('[data-terminal-status]')).to_have_count(0)
        expect(page.locator('[data-message="user"]').filter(has_text=prompt)).to_have_count(1)
        expect(page.locator('[data-message="assistant"]').filter(has_text=answer)).to_have_count(1)
        assert _run_terminal_statuses(run['run_id']) == ['completed']
        assert _run_message_count(run['run_id'], 'user') == 1
        assert _run_message_count(run['run_id'], 'assistant') == 1


def test_scroll_up_during_long_stream_returns_to_bottom_by_button(stack: subprocess.Popen[str]) -> None:
    """Ручная прокрутка вверх не сбрасывается потоком; кнопка «Вниз» возвращает прижатие."""
    del stack
    prompt = f'long_thread: прокрутка {int(time.time())}'

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        # Arrange: невысокий viewport, чтобы длинный поток переполнил ленту;
        # reduced-motion отключает плавный скролл — проверяется логика прижатия.
        page.set_viewport_size({'width': 1280, 'height': 420})
        page.emulate_media(reduced_motion='reduce')
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)
        e2e._send_message(page, prompt)
        transcript = page.locator('[data-transcript="true"]')
        expect(transcript).to_be_visible()
        page.wait_for_function(
            """() => {
                const el = document.querySelector('[data-transcript="true"]');
                return Boolean(el) && el.scrollHeight > el.clientHeight + 400;
            }""",
            timeout=30_000,
        )
        expect(page.locator('[data-message="assistant"][data-streaming="true"]')).to_have_count(1)

        # Act: пользователь уходит вверх во время стрима.
        transcript.evaluate("(el) => { el.scrollTop = 0; el.dispatchEvent(new Event('scroll', {bubbles: true})); }")
        expect(transcript).to_have_attribute('data-unpinned', 'true', timeout=5_000)
        bottom = page.locator('[data-transcript-action="bottom"]')
        expect(bottom).to_be_visible()
        page.wait_for_function(
            """() => {
                const button = document.querySelector('[data-transcript-action="bottom"]');
                const style = button && getComputedStyle(button);
                return Boolean(style) && style.visibility === 'visible' && parseFloat(style.opacity) > 0.9;
            }""",
            timeout=5_000,
        )
        page.wait_for_timeout(1200)

        # Assert: поток не перехватил прокрутку, кнопка остаётся доступной.
        expect(page.locator('[data-message="assistant"][data-streaming="true"]')).to_have_count(1)
        during = transcript.evaluate(
            '(el) => ({top: el.scrollTop, bottom: el.scrollHeight - el.scrollTop - el.clientHeight})'
        )
        assert during['top'] <= 5, during
        assert during['bottom'] > 48, during
        expect(transcript).to_have_attribute('data-unpinned', 'true')

        # Act: кнопка «Вниз» возвращает прижатие к низу.
        bottom.click()
        expect(transcript).not_to_have_attribute('data-unpinned', 'true', timeout=5_000)
        page.wait_for_timeout(800)
        after_click = transcript.evaluate(
            '(el) => ({top: el.scrollTop, height: el.scrollHeight, client: el.clientHeight, '
            'distance: el.scrollHeight - el.scrollTop - el.clientHeight})'
        )
        assert after_click['distance'] <= 48, after_click
        expect(page.get_by_text('e2e-long: завершено', exact=False)).to_be_visible(timeout=60_000)
        expect(page.locator('[data-status-badge]')).to_contain_text('завершён')
        page.wait_for_timeout(300)
        final = transcript.evaluate(
            '(el) => ({top: el.scrollTop, bottom: el.scrollHeight - el.scrollTop - el.clientHeight})'
        )
        assert final['bottom'] <= 48, final
        assert not console_errors, console_errors[:5]


def test_awaiting_decision_reload_restores_card_without_stop_or_banner(stack: subprocess.Popen[str]) -> None:
    """Reload на паузе HITL возвращает карточку, скрывая Stop и дублирующий баннер."""
    del stack
    prompt = f'hitl: reload паузы {int(time.time() * 1000)}'

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        # Arrange
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)
        e2e._send_message(page, prompt)
        expect(page.get_by_text('Требуется подтверждение', exact=True)).to_be_visible(timeout=60_000)
        dock = page.locator('[data-approvals="true"]')
        expect(dock).to_be_visible()
        expect(dock.get_by_text(e2e._HITL_ARG_VALUE, exact=False)).to_be_visible()
        proposal_id = dock.locator('[data-action="open-review"]').get_attribute('data-proposal')
        assert proposal_id
        conversation_id = e2e._current_conversation_id(page)
        assert conversation_id
        expect(page.locator('[data-action="cancel-run"]')).to_have_count(0)
        expect(page.locator('[data-composer-dock] [data-action="send"]')).to_be_disabled()
        expect(page.locator('[data-chat-panel] [data-notice]')).to_have_count(0)

        # Act
        page.reload(wait_until='domcontentloaded')

        # Assert: карточка восстановлена, Stop скрыт, верхний дубль-баннер отсутствует.
        expect(page).to_have_url(f'{e2e._BASE_URL}/chat/{conversation_id}')
        expect(page.get_by_text('Требуется подтверждение', exact=True)).to_be_visible(timeout=60_000)
        dock = page.locator('[data-approvals="true"]')
        expect(dock).to_be_visible()
        expect(dock.get_by_text(e2e._HITL_ARG_VALUE, exact=False)).to_be_visible()
        expect(dock.locator('[data-action="open-review"]')).to_have_attribute('data-proposal', proposal_id)
        expect(page.locator('[data-action="cancel-run"]')).to_have_count(0)
        expect(page.locator('[data-composer-dock] [data-action="send"]')).to_be_disabled()
        expect(page.locator('[data-chat-panel] [data-notice]')).to_have_count(0)
        assert e2e._proposal_status_by_id(proposal_id) == 'pending'
        assert e2e._proposal_decisions(proposal_id) == 0
        assert not console_errors, console_errors[:5]


def test_queue_steer_and_cancel_contract(  # noqa: PLR0915 - линейный сценарий очереди/steer/отмены
    stack: subprocess.Popen[str],
) -> None:
    """Очередь и «Отправить сейчас» вливаются в запуск; отмена закрывает очередь."""
    del stack
    prompt = f'steer_queue: очередь {int(time.time())}'
    queued_text = f'уточнение в очередь {int(time.time())}'

    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        # Arrange
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)
        e2e._send_message(page, prompt)
        expect(page.get_by_text('работа ещё идёт', exact=False)).to_be_visible(timeout=60_000)
        expect(page.locator('[data-status-badge]')).to_contain_text('выполняется')

        # Act: сообщение в очередь во время running, затем «Отправить сейчас».
        e2e._fill_composer(page, queued_text)
        expect(page.locator('[data-composer-dock] [data-action="send"]')).to_be_visible()
        expect(page.locator('[data-action="cancel-run"]')).to_have_count(0)
        e2e._composer(page).press('Enter')
        outbox = page.locator('[data-outbox="true"]')
        expect(outbox).to_be_visible(timeout=20_000)
        expect(outbox.get_by_text(queued_text, exact=True)).to_be_visible()
        expect(page.locator('[data-action="send-now"]')).to_be_visible()
        expect(page.locator('[data-message="user"]').filter(has_text=queued_text)).to_have_count(1)
        page.locator('[data-action="send-now"]').click()

        # Assert: очередь доставлена, ответ содержит её текст, дублей нет.
        expect(page.locator('[data-outbox="true"]')).to_have_count(0, timeout=30_000)
        expect(page.get_by_text(f'e2e-steer-ответ: {queued_text}', exact=False)).to_be_visible(timeout=60_000)
        expect(page.locator('[data-status-badge]')).to_contain_text('завершён')
        expect(page.locator('[data-message="user"]').filter(has_text=queued_text)).to_have_count(1)
        expect(page.locator('[data-message="assistant"]').filter(has_text=queued_text)).to_have_count(1)
        run = _latest_run()
        assert run['status'] == 'completed', run
        assert e2e._run_last_status(run['run_id']) == 'completed'
        queue_rows = _run_queue_rows(run['run_id'])
        assert [row['state'] for row in queue_rows] == ['delivered'], queue_rows
        assert any(bool(payload.get('steering')) for payload in _run_status_payloads(run['run_id']))

        # Act: новый чат — очередь перед кооперативной отменой.
        page.locator('[data-action="new-chat"]').click()
        expect(page).to_have_url(f'{e2e._BASE_URL}/chat')
        expect(page.locator('[data-mode="welcome"]')).to_be_visible()
        slow_prompt = f'slow: отмена с очередью {int(time.time())}'
        e2e._send_message(page, slow_prompt)
        expect(page.get_by_text('работа ещё идёт', exact=False)).to_be_visible(timeout=60_000)
        cancel_queued = f'в очередь перед отменой {int(time.time())}'
        e2e._fill_composer(page, cancel_queued)
        e2e._composer(page).press('Enter')
        expect(page.locator('[data-outbox="true"]')).to_be_visible(timeout=20_000)
        expect(page.locator('[data-outbox="true"]').get_by_text(cancel_queued, exact=True)).to_be_visible()
        expect(page.locator('[data-action="cancel-run"]')).to_be_visible()
        page.locator('[data-action="cancel-run"]').click()

        # Assert: отмена терминальна, outbox очищен, очередь закрыта как cancelled.
        expect(page.locator('[data-terminal-status="cancelled"]').first).to_be_visible(timeout=60_000)
        expect(page.locator('[data-outbox="true"]')).to_have_count(0)
        cancelled_run = _latest_run()
        assert cancelled_run['status'] == 'cancelled', cancelled_run
        assert e2e._run_last_status(cancelled_run['run_id']) == 'cancelled'
        states = [row['state'] for row in _run_queue_rows(cancelled_run['run_id'])]
        assert states == ['cancelled'], states
        assert not console_errors, console_errors[:5]


def test_concurrent_approve_from_two_pages_records_one_decision(stack: subprocess.Popen[str]) -> None:
    """Два независимых подтверждения с двух страниц дают ровно одно решение в БД."""
    del stack
    prompt = f'hitl: два окна {int(time.time() * 1000)}'

    with (
        sync_playwright() as playwright,
        e2e.open_two_pages(playwright) as (_browser, page_b, page_a, errors_b, errors_a),
    ):
        # Arrange: обе страницы залогинены, B создаёт паузу, A открывает тот же разговор.
        e2e._login_both((page_b, page_a))
        e2e._nav(page_b, 'chat').click()
        e2e._send_message(page_b, prompt)
        expect(page_b.get_by_text('Требуется подтверждение', exact=True)).to_be_visible(timeout=60_000)
        conversation_id = e2e._current_conversation_id(page_b)
        assert conversation_id
        proposal = e2e._latest_proposal()
        proposal_id = proposal['proposal_id']
        run_id = proposal['run_id']
        page_a.goto(f'{e2e._BASE_URL}/chat/{conversation_id}', wait_until='domcontentloaded')
        dock_a = page_a.locator('[data-approvals="true"]')
        expect(dock_a).to_be_visible(timeout=60_000)
        expect(dock_a.get_by_text(e2e._HITL_ARG_VALUE, exact=False)).to_be_visible()
        approve_a = dock_a.get_by_role('button', name='Подтвердить', exact=True)
        approve_b = page_b.locator('[data-approvals="true"]').get_by_role('button', name='Подтвердить', exact=True)
        expect(approve_a).to_be_visible()
        expect(approve_b).to_be_visible()

        # Act: оба клика уходят до обновления карточек во второй странице.
        approve_a.evaluate('(el) => el.click()')
        approve_b.evaluate('(el) => el.click()')

        # Assert: ровно одна запись решения и один финальный ответ.
        expect(page_b.locator('[data-approvals="true"]')).to_have_count(0, timeout=60_000)
        expect(page_a.locator('[data-approvals="true"]')).to_have_count(0, timeout=60_000)
        final = 'e2e-hitl: продолжение завершено: approve'
        expect(page_b.get_by_text(final, exact=True)).to_be_visible(timeout=60_000)
        expect(page_a.get_by_text(final, exact=True)).to_be_visible(timeout=60_000)
        assert e2e._proposal_decisions(proposal_id) == 1
        assert e2e._proposal_status_by_id(proposal_id) == 'approved'
        recorded = e2e._latest_decision()
        assert recorded['proposal_id'] == proposal_id, recorded
        assert recorded['decision'] == 'approve', recorded
        assert e2e._run_last_status(run_id) == 'completed'
        assert _run_message_count(run_id, 'assistant') == 1
        assert not errors_a, errors_a[:5]
        assert not errors_b, errors_b[:5]
