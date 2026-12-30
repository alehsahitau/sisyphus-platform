"""Проверка пользовательского черновика через Reflex upload и настоящий браузер."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.e2e import test_reflex_worker_acceptance as e2e

if TYPE_CHECKING:
    import subprocess

pytestmark = pytest.mark.e2e


def test_chat_preview_compact_and_detach_before_send(stack: subprocess.Popen[str]) -> None:
    """До явного вопроса ни файл, ни команда не должны начинать запуск."""
    del stack
    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._open_chat(page)
        page.locator('[data-attachment-trigger]').click()
        picker = page.locator('[data-attachment-popover]')
        expect(picker).to_be_visible()
        picker.locator('input[type=file]').set_input_files(
            {'name': 'notes.txt', 'mimeType': 'text/plain', 'buffer': b'Workspace draft 42'}
        )
        preview = page.locator('[data-attachment-preview]')
        expect(preview).to_contain_text('Workspace draft 42', timeout=15_000)
        page.keyboard.press('Escape')
        e2e._send_message(page, '/compact brief')
        expect(e2e._composer(page)).to_have_value('/compact brief\n')
        expect(preview).to_be_visible()
        page.locator('[data-attachment-remove]').click()
        expect(preview).to_have_count(0)
        e2e._fill_composer(page, 'ordinary question')
        e2e._composer(page).press('Enter')
        expect(page.get_by_text('e2e-ответ: ordinary question', exact=True).last).to_be_visible(timeout=60_000)
        assert not console_errors, console_errors[:5]


def test_edit_paused_automation_keeps_it_paused_after_reload(stack: subprocess.Popen[str]) -> None:
    """Пауза должна пережить изменение формы и полную перезагрузку страницы."""
    del stack
    with sync_playwright() as playwright, e2e.open_page(playwright) as (_browser, _context, page, console_errors):
        page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
        e2e._login(page)
        e2e._nav(page, 'settings').click()
        section = page.locator('#settings-automations')
        section.locator('[data-action="new-automation"]').click()
        dialog = page.locator('[data-automation-dialog]')
        dialog.locator('#automation-name').fill('E2E research digest')
        dialog.locator('#automation-digest-title').fill('Workspace weekly notes')
        dialog.locator('#automation-question-template').fill('Какие темы стоит изучить?')
        dialog.locator('#automation-question-template').blur()
        dialog.locator('[data-action="save-automation"]').click()
        title = section.get_by_text('E2E research digest', exact=True)
        expect(title).to_be_visible()
        row = title.locator('xpath=ancestor::*[.//*[@data-action="toggle-automation"]][1]')
        toggle = row.locator('[data-action="toggle-automation"]')
        expect(toggle).to_be_checked()
        toggle.click()
        expect(toggle).not_to_be_checked()
        row.locator('[data-action="edit-automation"]').click()
        dialog.locator('#automation-timezone').fill('Europe/Minsk')
        dialog.locator('#automation-timezone').blur()
        dialog.locator('[data-action="save-automation"]').click()
        expect(dialog).not_to_be_visible()
        page.reload(wait_until='domcontentloaded')
        expect(row).to_contain_text('Europe/Minsk')
        expect(toggle).not_to_be_checked()
        row.locator('[data-action="delete-automation"]').click()
        page.locator('[data-action="delete-automation-confirm"]').click()
        expect(title).to_have_count(0)
        assert not console_errors, console_errors[:5]
