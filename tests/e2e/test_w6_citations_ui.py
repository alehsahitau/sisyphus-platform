"""W6 E2E: чипы citations памяти, Evidence Drawer, reload, share, EN/RU и адаптивность.

Платформенный источник citations — только файл активной ревизии памяти
(`memory:<path>@rev<N>`). В E2E файловая память выключена (`FILE_MEMORY_ENABLED=false`),
поэтому чипы приходят из metadata ответа, а детали owner-scoped резолвера честно
показывают `unavailable` без раскрытия содержимого.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.e2e import _fake_worker, test_reflex_worker_acceptance as e2e

if TYPE_CHECKING:
    import subprocess

    from playwright.sync_api import Page

pytestmark = pytest.mark.e2e

_REF_CONFIRMED = _fake_worker._CITATION_REF_CONFIRMED
_REF_BETA = _fake_worker._CITATION_REF_BETA
_REF_CHANGED = _fake_worker._CITATION_REF_CHANGED
_REF_MISSING = _fake_worker._CITATION_REF_MISSING
_REF_FOREIGN = _fake_worker._CITATION_REF_FOREIGN
_ALL_REFS = (_REF_CONFIRMED, _REF_BETA, _REF_CHANGED, _REF_MISSING, _REF_FOREIGN)


def _set_locale_value(locale: str) -> None:
    """Сменить язык E2E-пользователя в БД вне потока Playwright."""

    async def _set_locale() -> None:
        import asyncpg  # noqa: PLC0415 - тестовая утилита читает целевую БД

        connection = await asyncpg.connect(dsn=e2e._plain_dsn(), timeout=3.0)
        try:
            await connection.execute(
                'UPDATE app.users SET locale = $2 WHERE user_id = $1',
                e2e._E2E_USER,
                locale,
            )
        finally:
            await connection.close()

    e2e._run_separate_loop(_set_locale)


def _login_until(page: Page, heading_name: str) -> None:
    """Войти в новом контексте и дождаться стартового экрана на нужном языке."""
    login = page.get_by_placeholder('Логин')
    expect(login).to_be_visible(timeout=e2e._LOGIN_TIMEOUT_MS)
    login.fill(e2e._E2E_USERNAME)
    page.get_by_placeholder('Пароль').fill(e2e._E2E_PASSWORD)
    submit = page.get_by_role('button', name='Войти', exact=True)
    expect(submit).to_be_visible()
    expect(submit).to_be_enabled()
    submit.click()
    expect(page.get_by_role('heading', name=heading_name, exact=True)).to_be_visible(timeout=e2e._LOGIN_TIMEOUT_MS)


def _chip(page: Page, ref: str) -> Any:
    return page.locator(f'[data-citation-chip][data-citation-ref="{ref}"]')


def _wait_focus_chip(page: Page, ref: str) -> None:
    page.wait_for_function(
        """(ref) => {
            const active = document.activeElement;
            return !!active
                && active.getAttribute('data-citation-chip') === 'true'
                && active.getAttribute('data-citation-ref') === ref;
        }""",
        arg=ref,
        timeout=10_000,
    )


def _send_citation_prompt(page: Page) -> str:
    prompt = f'citation: e2e {int(time.time() * 1000)}'
    e2e._send_message(page, prompt)
    expect(page.get_by_text(_fake_worker._CITATION_FINAL, exact=False)).to_be_visible(timeout=60_000)
    expect(page.locator('[data-citation-chip]')).to_have_count(5, timeout=60_000)
    return prompt


def _observe_loading(page: Page) -> None:
    page.evaluate(
        """() => {
            window.__citationLoadingSeen = false;
            const observer = new MutationObserver(() => {
                if (document.querySelector('[data-citation-loading]')) {
                    window.__citationLoadingSeen = true;
                }
            });
            observer.observe(document.body, {subtree: true, childList: true, attributes: true});
            window.__citationLoadingObserver = observer;
        }"""
    )


def test_citations_chips_drawer_focus_and_reload(stack: subprocess.Popen[str]) -> None:
    """Чипы памяти открывают drawer, фокус возвращается, reload восстанавливает ленту."""
    del stack
    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        dialogs: list[str] = []
        page.on('dialog', lambda dialog: dialogs.append(dialog.message))
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)
        _send_citation_prompt(page)

        assert page.locator('[data-citation-chip]').count() == 5
        confirmed_chip = _chip(page, _REF_CONFIRMED)
        expect(confirmed_chip).to_be_visible()
        expect(confirmed_chip).to_contain_text('Память')
        expect(confirmed_chip).to_contain_text('подтверждён')
        aria = confirmed_chip.get_attribute('aria-label') or ''
        assert 'Источник' in aria
        assert 'подтверждён' in aria
        for ref in _ALL_REFS:
            expect(_chip(page, ref)).to_be_visible()

        # Loading-кадр наблюдается до финального статуса; память выключена → unavailable.
        _observe_loading(page)
        confirmed_chip.click()
        drawer = page.locator('[data-citation-drawer]')
        expect(drawer).to_be_visible(timeout=10_000)
        expect(page.locator('[data-citation-drawer] [data-citation-status="unavailable"]')).to_be_visible(
            timeout=10_000
        )
        page.wait_for_function('() => window.__citationLoadingSeen === true', timeout=5_000)
        expect(drawer).to_contain_text('Источник недоступен')
        expect(drawer.locator('[data-citation-excerpt]')).to_have_count(0)
        expect(drawer).to_contain_text('Статус показывает состояние источника')
        assert page.locator('[data-citation-drawer]').count() == 1

        # Escape закрывает и возвращает фокус на исходный чип.
        page.keyboard.press('Escape')
        expect(page.locator('[data-citation-drawer]')).to_have_count(0, timeout=10_000)
        _wait_focus_chip(page, _REF_CONFIRMED)

        # Устаревшая ревизия и отсутствующий/чужой путь: честный unavailable без деталей.
        for ref in (_REF_CHANGED, _REF_MISSING, _REF_FOREIGN):
            _chip(page, ref).click()
            expect(page.locator('[data-citation-drawer]')).to_be_visible(timeout=10_000)
            expect(page.locator('[data-citation-drawer] [data-citation-status="unavailable"]')).to_be_visible(
                timeout=10_000
            )
            expect(page.locator('[data-citation-excerpt]')).to_have_count(0)
            page.keyboard.press('Escape')
            expect(page.locator('[data-citation-drawer]')).to_have_count(0, timeout=10_000)
            _wait_focus_chip(page, ref)

        # Reload восстанавливает чипы из metadata ответа.
        conversation_id = e2e._current_conversation_id(page)
        assert conversation_id
        page.goto(f'{e2e._BASE_URL}/chat/{conversation_id}', wait_until='domcontentloaded')
        expect(page.get_by_text(_fake_worker._CITATION_FINAL, exact=False)).to_be_visible(timeout=60_000)
        expect(page.locator('[data-citation-chip]')).to_have_count(5, timeout=60_000)
        _chip(page, _REF_CONFIRMED).click()
        expect(page.locator('[data-citation-drawer] [data-citation-status="unavailable"]')).to_be_visible(
            timeout=10_000
        )
        page.keyboard.press('Escape')
        expect(page.locator('[data-citation-drawer]')).to_have_count(0, timeout=10_000)
        assert not console_errors, console_errors[:5]
        assert dialogs == []


def test_citation_share_locale_theme_and_viewport_layout(  # noqa: PLR0915 - линейный сценарий
    stack: subprocess.Popen[str],
) -> None:
    """Share скрывает источники; EN/RU, обе темы и 375/1024/1440 без переполнения."""
    del stack
    try:
        with sync_playwright() as playwright, e2e.open_page(playwright) as (browser, _context, page, console_errors):
            page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
            e2e._login(page)
            e2e._open_chat(page)
            _send_citation_prompt(page)
            conversation_id = e2e._current_conversation_id(page)
            assert conversation_id

            # Share-срез не раскрывает источники и не монтирует шторку.
            page.get_by_role('button', name='Поделиться', exact=True).click()
            link = page.locator('[data-share-url]')
            expect(link).to_be_visible(timeout=20_000)
            share_url = link.inner_text().strip()
            assert f'{e2e._BASE_URL}/share/' in share_url
            share_context = browser.new_context()
            shared = share_context.new_page()
            try:
                shared.goto(share_url, wait_until='domcontentloaded')
                expect(shared.get_by_text(_fake_worker._CITATION_FINAL, exact=False)).to_be_visible(timeout=60_000)
                expect(shared.locator('[data-citation-chip]')).to_have_count(0)
                expect(shared.locator('[data-citation-drawer]')).to_have_count(0)
                assert 'data-citation' not in shared.content()
                assert 'memory:' not in shared.inner_text('body')
            finally:
                share_context.close()

            # Обе темы: шторка видна, фон меняется вместе с темой.
            page.emulate_media(color_scheme='light')
            e2e._assert_color_mode(page, 'light')
            page.set_viewport_size({'width': 1440, 'height': 900})
            _chip(page, _REF_CONFIRMED).click()
            expect(page.locator('[data-citation-drawer] [data-citation-status="unavailable"]')).to_be_visible(
                timeout=10_000
            )
            light_bg = page.locator('[data-citation-panel]').evaluate('el => getComputedStyle(el).backgroundColor')
            page.keyboard.press('Escape')
            expect(page.locator('[data-citation-drawer]')).to_have_count(0, timeout=10_000)

            page.emulate_media(color_scheme='dark')
            e2e._assert_color_mode(page, 'dark')
            _chip(page, _REF_CONFIRMED).click()
            expect(page.locator('[data-citation-drawer] [data-citation-status="unavailable"]')).to_be_visible(
                timeout=10_000
            )
            dark_bg = page.locator('[data-citation-panel]').evaluate('el => getComputedStyle(el).backgroundColor')
            assert dark_bg != light_bg
            page.keyboard.press('Escape')
            expect(page.locator('[data-citation-drawer]')).to_have_count(0, timeout=10_000)
            page.emulate_media(color_scheme='light')
            e2e._assert_color_mode(page, 'light')

            # 375/1024/1440: ни документ, ни лента, ни шторка не дают горизонтального overflow.
            for width, height in ((375, 812), (1024, 768), (1440, 900)):
                page.set_viewport_size({'width': width, 'height': height})
                expect(_chip(page, _REF_CONFIRMED)).to_be_visible(timeout=10_000)
                metrics = page.evaluate(
                    """() => {
                        const doc = document.documentElement;
                        const transcript = document.querySelector('[data-transcript]');
                        const chips = Array.from(document.querySelectorAll('[data-citation-chip]'));
                        return {
                            innerWidth: window.innerWidth,
                            docScroll: doc.scrollWidth,
                            docClient: doc.clientWidth,
                            transcriptScroll: transcript ? transcript.scrollWidth : 0,
                            transcriptClient: transcript ? transcript.clientWidth : 0,
                            chips: chips.map((chip) => {
                                const rect = chip.getBoundingClientRect();
                                return { left: rect.left, right: rect.right };
                            }),
                        };
                    }"""
                )
                assert metrics['docScroll'] <= metrics['docClient'] + 1, (width, metrics)
                assert metrics['transcriptScroll'] <= metrics['transcriptClient'] + 1, (width, metrics)
                assert metrics['chips'], metrics
                for chip_rect in metrics['chips']:
                    assert chip_rect['left'] >= -1, (width, chip_rect)
                    assert chip_rect['right'] <= metrics['innerWidth'] + 1, (width, chip_rect)

                _chip(page, _REF_CONFIRMED).click()
                panel = page.locator('[data-citation-panel]')
                expect(page.locator('[data-citation-drawer] [data-citation-status="unavailable"]')).to_be_visible(
                    timeout=10_000
                )
                page.wait_for_function(
                    """(width) => {
                        const panel = document.querySelector('[data-citation-panel]');
                        if (!panel) return false;
                        const rect = panel.getBoundingClientRect();
                        const inner = panel.querySelector('[data-citation-drawer]');
                        if (!inner) return false;
                        return rect.left >= -1
                            && rect.right <= width + 1
                            && inner.scrollWidth <= inner.clientWidth + 1;
                    }""",
                    arg=width,
                    timeout=5_000,
                )
                drawer_metrics = panel.evaluate(
                    """el => {
                        const rect = el.getBoundingClientRect();
                        const inner = el.querySelector('[data-citation-drawer]');
                        return {
                            left: rect.left,
                            right: rect.right,
                            scrollWidth: inner ? inner.scrollWidth : 0,
                            clientWidth: inner ? inner.clientWidth : 0,
                        };
                    }"""
                )
                assert drawer_metrics['left'] >= -1, (width, drawer_metrics)
                assert drawer_metrics['right'] <= width + 1, (width, drawer_metrics)
                assert drawer_metrics['scrollWidth'] <= drawer_metrics['clientWidth'] + 1, (
                    width,
                    drawer_metrics,
                )
                page.keyboard.press('Escape')
                expect(page.locator('[data-citation-drawer]')).to_have_count(0, timeout=10_000)

            # EN: подписи чипов, статусов, закрытия и дисклеймера переводятся.
            _set_locale_value('en')
            en_context = browser.new_context(viewport={'width': 1280, 'height': 800})
            en_page = en_context.new_page()
            try:
                en_page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
                _login_until(en_page, 'Today')
                en_page.goto(f'{e2e._BASE_URL}/chat/{conversation_id}', wait_until='domcontentloaded')
                expect(en_page.locator('[data-citation-chip]')).to_have_count(5, timeout=60_000)
                en_chip = _chip(en_page, _REF_CONFIRMED)
                expect(en_chip).to_contain_text('Memory')
                expect(en_chip).to_contain_text('confirmed')
                assert 'Source:' in (en_chip.get_attribute('aria-label') or '')
                en_chip.click()
                en_drawer = en_page.locator('[data-citation-drawer]')
                expect(en_drawer.locator('[data-citation-status="unavailable"]')).to_be_visible(timeout=10_000)
                expect(en_drawer).to_contain_text('Source unavailable')
                expect(en_page.locator('[data-citation-close]')).to_have_attribute('aria-label', 'Close source details')
                expect(en_drawer).to_contain_text('The status describes the source, not whether the claim is true.')
                en_page.keyboard.press('Escape')
                expect(en_page.locator('[data-citation-drawer]')).to_have_count(0, timeout=10_000)
            finally:
                en_context.close()
            assert not console_errors, console_errors[:5]
    finally:
        _set_locale_value('ru')
