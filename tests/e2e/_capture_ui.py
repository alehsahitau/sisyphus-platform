"""Захват скриншотов и геометрии UI для визуального аудита (ручной инструмент).

Поднимает стек E2E, входит и снимает: форму входа в обеих темах, разделы, чат в
динамических состояниях (tool-call, HITL, running, cancelled, ошибка, портал),
многошаговый rich-след (сводка, выборка 3 из 12, полный список, превью, 390 и
тёмная тема), историю с разными статусами запусков и ширины 390–1920. Рядом
пишется `geometry.json` с замерами документа, скроллера, композера, лаунчера
поддержки и колец фокуса. Файлы идут в `.ui_tests/`, имена детерминированные.

Запуск: `uv run python -m tests.e2e._capture_ui`.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, expect, sync_playwright

from tests.e2e import _harness, test_reflex_worker_acceptance as e2e

OUT = Path(os.environ.get('SISYPHUS_UI_AUDIT_OUT', '.ui_tests'))

#: Маршрут и имя файла для каждого раздела платформы.
SECTIONS: tuple[tuple[str, str], ...] = (
    ('/today', 'today'),
    ('/memory', 'memory'),
    ('/mcp', 'mcp'),
    ('/goals', 'goals'),
    ('/research', 'research'),
    ('/history', 'history'),
    ('/profile/settings', 'settings'),
    ('/docs', 'docs'),
)

#: Ширины приёмки: телефон, планшет, ноутбук, широкий монитор.
WIDTHS: tuple[int, ...] = (390, 768, 1024, 1280, 1440, 1920)

#: Высота кадра для замеров: одинаковая на всех ширинах, чтобы сравнивать layout.
WIDTH_HEIGHT = 900

_CHAT_URL = re.compile(r'/chat/([0-9a-zA-Z_-]+)$')


def _shot(page: Page, name: str) -> None:
    """Снять текущий экран без прокрутки всей страницы и без переходов."""
    page.screenshot(path=str(OUT / f'{name}.png'), full_page=False, animations='disabled', caret='hide')


def _wait_screen(page: Page, name: str) -> None:
    """Дождаться загрузки read-моделей экрана перед снимком.

    Навигация по SPA отдаёт оболочку сразу, а список раздела приходит запросом
    позже: без ожидания кадр фиксирует скелетон вместо содержимого.
    """
    expect(page.locator('[data-workspace-scroll]')).to_be_visible()
    if name == 'today':
        expect(page.locator('[data-composer-card]')).to_be_visible(timeout=20_000)
    elif name == 'chat':
        expect(page.locator('[data-chat-input]')).to_be_visible(timeout=20_000)
    page.wait_for_timeout(600)


def _capture_login(page: Page) -> None:
    """Снять форму входа в двух темах, не кадр `data-boot`.

    У анонимной страницы намеренно нет `data-palette`: `palette.js` запоминает
    первый увиденный атрибут как подсказку и «отравил» бы выбор пользователя.
    Тёмная тема поэтому включается через `prefers-color-scheme`, а применение
    подтверждается классом `dark` на корне Radix, иначе снимок мог оказаться
    копией светлого.
    """
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(e2e._BASE_URL, wait_until='domcontentloaded')
    expect(page.get_by_placeholder('Логин')).to_be_visible()
    expect(page.get_by_placeholder('Пароль')).to_be_visible()
    expect(page.get_by_role('button', name='Войти', exact=True)).to_be_enabled()
    expect(page.locator('[data-boot]')).to_have_count(0)
    e2e._wait_auth_state(page)
    _shot(page, 'login')

    page.emulate_media(color_scheme='dark')
    e2e._assert_color_mode(page, 'dark')
    _shot(page, 'login_dark')

    page.emulate_media(color_scheme='light')
    e2e._assert_color_mode(page, 'light')


def _capture_sections(page: Page) -> None:
    """Снять разделы по маршрутам."""
    for route, name in SECTIONS:
        page.goto(f'{e2e._BASE_URL}{route}', wait_until='domcontentloaded')
        expect(page.locator('[data-workspace-scroll]')).to_be_visible()
        page.wait_for_timeout(2000)
        _shot(page, f'section_{name}')


def _wait_turn_done(page: Page) -> None:
    """Дождаться терминального завершения хода: слот снова показывает отправку."""
    expect(page.locator('[data-composer-dock] [data-action="send"]')).to_be_visible(timeout=60_000)
    expect(page.locator('[data-status-badge]')).not_to_contain_text('выполняется')


def _assert_no_service_numbers(text: str, *, where: str) -> None:
    """В сводке шага не должно быть служебных чисел, попыток и «готово»."""
    assert not re.search(r'\d', text), f'{where}: служебные числа в сводке {text!r}'
    for marker in ('Шаг ', 'попыт', 'готово', 'выполнено', '<0,1 с'):
        assert marker not in text, f'{where}: служебная подпись {marker!r} в {text!r}'


def _assert_no_raw_preview(text: str, *, where: str) -> None:
    """В превью шага нет сырого JSON, идентификаторов, времени и попыток."""
    for marker in (
        'page_id',
        'page_fixture_secret',
        '{"status"',
        'Шаг ',
        'попыт',
        'готово',
        '<0,1 с',
    ):
        assert marker not in text, f'{where}: служебный фрагмент {marker!r} в {text!r}'


def _capture_chat_states(page: Page) -> str:  # noqa: PLR0915 - линейный сценарий съёмки состояний чата
    """Снять чат: tool-call, HITL, running, cancelled и терминальную ошибку."""
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(f'{e2e._BASE_URL}/chat', wait_until='domcontentloaded')
    page.locator('[data-action="new-chat"]').click()
    expect(page.locator('[data-mode="welcome"]')).to_be_visible()
    _shot(page, 'chat_welcome')

    tool_prompt = 'Найди в памяти подтверждённые факты для ответа'
    e2e._send_message(page, tool_prompt)
    expect(page.locator('[data-activity="true"]')).to_have_count(1)
    expect(page.get_by_text('В памяти нашлось два подтверждённых факта', exact=False).first).to_be_visible(
        timeout=30_000
    )
    _wait_turn_done(page)
    _shot(page, 'chat_tool_call')
    bar = page.locator('[data-transcript] [data-activity="true"]').first
    summary_text = bar.inner_text().strip()
    assert summary_text == 'Поиск в памяти', summary_text
    _assert_no_service_numbers(summary_text, where='сводка шага памяти')
    group = bar.locator('xpath=ancestor::details[1]')
    assert group.evaluate('(el) => el.open') is False
    bar.click()
    expect(group).to_have_js_property('open', True)
    expect(group.locator('[data-step]')).to_have_count(1)
    expect(group.get_by_text('Запуск платёжного сервиса', exact=True)).to_be_visible()
    expect(group.get_by_text('Развитие витрины данных', exact=True)).to_be_visible()
    expect(group.get_by_text('Вывел платёжный сервис в прод', exact=False).first).to_be_visible()
    expect(group.get_by_text('Собрал витрину данных для продуктовой аналитики', exact=False).first).to_be_visible()
    expect(group.get_by_text('Из памяти', exact=True)).to_be_visible()
    expect(group.locator('[data-activity-based-on="memory"]')).to_have_count(0)
    expanded_text = group.inner_text()
    _assert_no_raw_preview(expanded_text, where='раскрытая память')
    assert '"query"' not in expanded_text, expanded_text
    assert 'подтверждённые факты для ответа' not in expanded_text, expanded_text
    _shot(page, 'chat_tool_expanded')
    bar.click()
    expect(group).to_have_js_property('open', False)

    e2e._send_message(page, 'Проверь внешний вызов перед отправкой')
    expect(page.get_by_text('Требуется подтверждение', exact=True)).to_be_visible(timeout=60_000)
    dock = page.locator('[data-approvals="true"]')
    expect(dock).to_be_visible()
    _shot(page, 'chat_hitl')
    # Карточку надо закрыть решением: при `awaiting_decision` очередь хода не
    # принимается, и следующие сценарии упёрлись бы в паузу, а не в запуск.
    dock.get_by_role('button', name='Отклонить', exact=True).click()
    dock.locator('[data-approval-action="reject-confirm"]').click()
    expect(page.get_by_text('Действие отклонено. Продолжаю работу.', exact=True)).to_be_visible(timeout=60_000)
    _wait_turn_done(page)
    _shot(page, 'chat_hitl_resolved')

    e2e._send_message(page, 'Сделай развёрнутый план проверки результата')
    expect(page.get_by_text('Проверяю условие задачи', exact=False).first).to_be_visible(timeout=30_000)
    expect(page.locator('[data-status-badge]')).to_contain_text('выполняется')
    running_bar = page.locator('[data-transcript] [data-activity="true"]').last
    expect(running_bar).to_contain_text('Ищу в памяти')
    # Активный шаг и текст ответа уже есть: отдельная live-строка не дублирует их.
    expect(page.locator('[data-live-run="true"]')).to_have_count(0)
    _shot(page, 'chat_running')
    # Непустой черновик возвращает кнопку очереди вместо Stop и подсказку под полем.
    field = page.locator('[data-chat-panel] [data-chat-input]')
    field.fill('Уточни: добавь ссылки на источники')
    page.wait_for_timeout(600)
    expect(page.locator('[data-composer-dock] [data-action="send"]')).to_be_visible()
    expect(page.locator('[data-action="cancel-run"]')).to_have_count(0)
    queue_notice = page.locator('[data-composer-queue-notice="true"]')
    expect(queue_notice).to_be_visible()
    expect(queue_notice).to_contain_text('Сообщение попадёт в очередь')
    _shot(page, 'chat_running_steer')
    field.fill('')
    page.wait_for_timeout(600)
    expect(queue_notice).to_have_count(0)
    expect(page.locator('[data-composer-dock] [data-action="cancel-run"]')).to_be_visible()
    e2e._cancel_run(page).click()
    expect(page.locator('[data-terminal-status="cancelled"]').first).to_be_visible(timeout=30_000)
    expect(page.locator('[data-status-badge]')).to_contain_text('остановлен')
    _wait_turn_done(page)
    _shot(page, 'chat_cancelled')

    e2e._send_message(page, 'Сформируй ответ при недоступном провайдере')
    expect(
        page.get_by_text(
            'Провайдер модели недоступен. Проверьте ключ и модель в настройках или выберите другую модель.', exact=True
        ).first
    ).to_be_visible(timeout=30_000)
    expect(page.locator('[data-status-badge]')).to_contain_text('ошибка')
    _shot(page, 'chat_error')

    match = _CHAT_URL.search(page.url)
    assert match is not None, page.url
    return str(match.group(1))


def _capture_chat_dark_portals(page: Page) -> None:
    """Снять тёмную тему чата и открытые порталы: меню темы и поповер параметров."""
    page.emulate_media(color_scheme='dark')
    e2e._assert_color_mode(page, 'dark')
    _shot(page, 'chat_dark')
    page.locator('[data-theme-toggle]').click()
    expect(page.get_by_role('menu')).to_be_visible()
    _shot(page, 'theme_menu_dark')
    page.keyboard.press('Escape')
    expect(page.get_by_role('menu')).to_be_hidden()
    page.locator('[data-composer-settings="true"]').click()
    expect(page.locator('[data-composer-menu="true"]')).to_be_visible()
    _shot(page, 'composer_menu_dark')
    page.keyboard.press('Escape')
    expect(page.locator('[data-composer-menu="true"]')).to_be_hidden()

    page.emulate_media(color_scheme='light')
    e2e._assert_color_mode(page, 'light')


def _capture_history_states(page: Page) -> None:
    """Снять историю, где одновременно живут completed, cancelled и running."""
    page.set_viewport_size({'width': 1440, 'height': 1100})
    e2e._send_message(page, 'Сделай развёрнутый план проверки для истории')
    expect(page.get_by_text('Проверяю условие задачи', exact=False).first).to_be_visible(timeout=30_000)
    expect(page.locator('[data-status-badge]')).to_contain_text('выполняется')
    match = _CHAT_URL.search(page.url)
    assert match is not None, page.url
    conversation_id = match.group(1)

    e2e._nav(page, 'history').click()
    expect(page.get_by_role('heading', name='История', exact=True)).to_be_visible()
    runs = page.locator('#history-runs')
    expect(runs).to_be_visible()
    expect(runs.get_by_text('выполняется', exact=True).first).to_be_visible(timeout=30_000)
    for status in ('завершён', 'остановлен'):
        expect(runs.get_by_text(status, exact=True).first).to_be_visible()
    _shot(page, 'history_states')
    runs.screenshot(path=str(OUT / 'history_runs.png'))

    # Живой запуск останавливаем до широких кадров: иначе он завершится сам и
    # кадр `running` перестал бы быть воспроизводимым.
    page.goto(f'{e2e._BASE_URL}/chat/{conversation_id}', wait_until='domcontentloaded')
    expect(page.get_by_text('Проверяю условие задачи', exact=False).first).to_be_visible(timeout=30_000)
    e2e._cancel_run(page).click()
    expect(page.locator('[data-terminal-status="cancelled"]').first).to_be_visible(timeout=30_000)
    page.set_viewport_size({'width': 1440, 'height': 900})


#: Запрос многошаговой съёмки и E2E-сценария rich-шагов.
_MULTISTEP_PROMPT = 'Сделай многошаговый разбор задачи и источников'

#: Замер ответа, пузыря пользователя и композера: видно ли всё над доком.
_MULTISTEP_GEOMETRY_JS = """
() => {
  const rect = (node) => {
    if (!node) return null;
    const r = node.getBoundingClientRect();
    return {
      x: r.x,
      y: r.y,
      left: r.left,
      top: r.top,
      width: r.width,
      height: r.height,
      right: r.right,
      bottom: r.bottom,
    };
  };
  const doc = document.documentElement;
  const transcript = document.querySelector('[data-transcript="true"]');
  const action = document.querySelector('[data-transcript-action="bottom"]');
  const actionStyle = action ? window.getComputedStyle(action) : null;
  const composer = document.querySelector('[data-composer-dock]') || document.querySelector('[data-composer-card]');
  const answers = document.querySelectorAll('[data-message="assistant"]');
  const answer = answers.length ? answers[answers.length - 1] : null;
  const answerText = answer ? answer.querySelector('[data-message-text="true"]') : null;
  const heading = answerText ? answerText.querySelector('h1, h2, h3, h4') : null;
  const users = document.querySelectorAll('[data-message="user"]');
  const user = users.length ? users[users.length - 1] : null;
  const userText = user ? user.querySelector('[data-message-text="true"]') : null;
  const groupSummary = document.querySelector('[data-transcript] [data-activity="true"]');
  return {
    viewport: {width: window.innerWidth, height: window.innerHeight},
    transcript: rect(transcript),
    transcriptScrollTop: transcript ? transcript.scrollTop : null,
    scrollButton: rect(action),
    scrollButtonVisible: Boolean(
      actionStyle &&
      actionStyle.display !== 'none' &&
      actionStyle.visibility !== 'hidden' &&
      parseFloat(actionStyle.opacity) > 0.5
    ),
    user: rect(user),
    userText: rect(userText),
    userTextValue: userText ? (userText.innerText || '').trim() : '',
    answer: rect(answer),
    answerText: rect(answerText),
    heading: rect(heading),
    headingText: heading ? (heading.textContent || '').trim() : '',
    composer: rect(composer),
    groupSummary: rect(groupSummary),
    horizontalScroll: {
      document: doc.scrollWidth > doc.clientWidth + 1,
      documentDelta: doc.scrollWidth - doc.clientWidth,
      transcript: transcript ? transcript.scrollWidth > transcript.clientWidth + 1 : null,
      transcriptDelta: transcript ? transcript.scrollWidth - transcript.clientWidth : null,
    },
  };
}
"""


def _scroll_transcript_top(page: Page) -> None:
    """Прокрутить ленту в начало: после resize пузырь пользователя не должен клипаться."""
    page.evaluate(
        """() => {
            const transcript = document.querySelector('[data-transcript="true"]');
            if (!transcript) return;
            transcript.scrollTop = 0;
            transcript.dispatchEvent(new Event('scroll', {bubbles: true}));
        }"""
    )
    page.wait_for_timeout(250)


def _scroll_transcript_to_fit_answer(page: Page) -> None:
    """Минимально прокрутить ленту от верха, чтобы текст ответа не резался снизу."""
    page.evaluate(
        """() => {
            const transcript = document.querySelector('[data-transcript="true"]');
            if (!transcript) return;
            const answers = document.querySelectorAll('[data-message="assistant"]');
            const answer = answers.length ? answers[answers.length - 1] : null;
            const text = answer ? answer.querySelector('[data-message-text="true"]') : null;
            if (!text) return;
            const transcriptRect = transcript.getBoundingClientRect();
            const textRect = text.getBoundingClientRect();
            const gap = 2;
            const excess = Math.ceil(textRect.bottom - (transcriptRect.bottom - gap));
            if (excess > 0) transcript.scrollTop += excess;
            transcript.dispatchEvent(new Event('scroll', {bubbles: true}));
        }"""
    )
    page.wait_for_timeout(250)


def _multistep_geometry(page: Page) -> dict[str, Any]:
    """Снять геометрию ленты, пузыря пользователя, ответа и композера в текущем viewport."""
    measured = page.evaluate(_MULTISTEP_GEOMETRY_JS)
    assert isinstance(measured, dict), measured
    return measured


def _assert_multistep_user_visible(geometry: dict[str, Any], *, prompt: str, where: str) -> None:
    """Текст последней реплики пользователя непустой и не обрезан краями ленты."""
    transcript = geometry.get('transcript')
    user_text = geometry.get('userText')
    viewport = geometry.get('viewport')
    assert isinstance(transcript, dict), (where, geometry)
    assert isinstance(user_text, dict), (where, geometry)
    assert isinstance(viewport, dict), (where, geometry)
    value = str(geometry.get('userTextValue') or '')
    assert value, f'{where}: пустой текст реплики пользователя ({geometry})'
    assert prompt in value, f'{where}: текст реплики пользователя не найден ({value!r})'
    assert user_text.get('height', 0) > 0, (where, geometry)
    scroll_top = geometry.get('transcriptScrollTop')
    assert isinstance(scroll_top, (int, float)), (where, geometry)
    assert 0 <= scroll_top <= 48, (where, geometry)
    assert user_text['top'] >= 0, (where, geometry)
    assert user_text['top'] >= transcript['top'] - 1, (where, geometry)
    assert user_text['bottom'] <= transcript['bottom'] + 1, (where, geometry)
    assert user_text['bottom'] <= viewport['height'] + 1, (where, geometry)


def _assert_multistep_answer_visible(geometry: dict[str, Any]) -> None:
    """Текст ответа целиком в ленте, заголовок и первая строка выше композера."""
    transcript = geometry.get('transcript')
    composer = geometry.get('composer')
    answer = geometry.get('answer')
    answer_text = geometry.get('answerText')
    heading = geometry.get('heading')
    viewport = geometry.get('viewport')
    assert isinstance(transcript, dict), geometry
    assert isinstance(composer, dict), geometry
    assert isinstance(answer, dict), geometry
    assert isinstance(answer_text, dict), geometry
    assert isinstance(heading, dict), geometry
    assert isinstance(viewport, dict), geometry
    assert geometry.get('headingText') == 'Краткий вывод', geometry
    assert heading.get('height', 0) > 0, geometry
    assert answer['top'] < composer['top'], geometry
    assert answer_text['top'] < composer['top'], geometry
    assert answer_text['bottom'] <= transcript['bottom'] + 1, geometry
    assert heading['top'] < composer['top'], geometry
    assert heading['top'] >= 0, geometry
    assert heading['bottom'] <= viewport['height'], geometry


def _assert_scroll_button_clear(
    geometry: dict[str, Any],
    *,
    where: str,
    require_visible: bool = False,
) -> None:
    """Кнопка «Вниз» в собственной полосе под лентой и не пересекает текст."""
    transcript = geometry.get('transcript')
    button = geometry.get('scrollButton')
    assert isinstance(transcript, dict), (where, geometry)
    assert isinstance(button, dict), (where, geometry)
    if require_visible:
        assert geometry.get('scrollButtonVisible') is True, (where, geometry)
    # Полоса кнопки начинается за нижней границей скролла ленты.
    assert button['top'] >= transcript['bottom'] - 1, (where, geometry)
    for key in ('userText', 'answerText', 'heading'):
        rect = geometry.get(key)
        if not isinstance(rect, dict):
            continue
        overlaps = (
            button['left'] < rect['right']
            and button['right'] > rect['left']
            and button['top'] < rect['bottom']
            and button['bottom'] > rect['top']
        )
        assert not overlaps, (where, key, geometry)


def _capture_multistep_states(page: Page) -> dict[str, Any]:  # noqa: PLR0915 - линейный сценарий съёмки шагов
    """Снять многошаговый rich-сценарий: выборку 3 из 12, превью, полный след и 390."""
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(f'{e2e._BASE_URL}/chat', wait_until='domcontentloaded')
    page.locator('[data-action="new-chat"]').click()
    expect(page.locator('[data-mode="welcome"]')).to_be_visible()
    e2e._send_message(page, _MULTISTEP_PROMPT)
    expect(page.locator('[data-message="assistant"]').filter(has_text='Краткий вывод')).to_be_visible(timeout=60_000)
    expect(page.get_by_text('5 из 7', exact=False).first).to_be_visible()
    _wait_turn_done(page)

    groups = page.locator('[data-transcript] [data-activity="true"]')
    expect(groups).to_have_count(1)
    bar = groups.last
    run_id = bar.get_attribute('data-run-id')
    assert run_id
    summary_text = bar.inner_text().strip()
    assert summary_text == 'Ход работы', summary_text
    _assert_no_service_numbers(summary_text, where='сводка многошагового запуска')
    details = page.locator(f'[id="activity-details-{run_id}"]')
    assert details.evaluate('(el) => el.open') is False
    background = page.evaluate(
        """(runId) => {
            const summary = document.querySelector(`[id="activity-details-${runId}"] > summary`);
            return summary ? getComputedStyle(summary).backgroundColor : null;
        }""",
        run_id,
    )
    assert background in {'rgba(0, 0, 0, 0)', 'transparent'}, background
    _shot(page, 'multistep_1440_collapsed')

    bar.click()
    assert details.evaluate('(el) => el.open') is True
    expect(details.locator('[data-step]')).to_have_count(3)
    sample = details.locator('[data-activity-sample="true"]')
    expect(sample).to_be_visible()
    expect(sample).to_have_text('Последние 3 из 12')
    for label in ('Поиск в памяти', 'Страница открыта', 'Поиск в интернете'):
        expect(details.locator('[data-step]').filter(has_text=label)).to_have_count(1)
    full_button = details.locator('[data-action="show-full-activity"]')
    expect(full_button).to_contain_text('Показать все шаги (12)')
    visibility = _multistep_geometry(page)
    _assert_multistep_answer_visible(visibility)
    _assert_scroll_button_clear(visibility, where='многошаговый 1440')
    _shot(page, 'multistep_1440_expanded')

    page_step = details.locator('[data-step]').filter(has_text='Страница открыта')
    page_step.locator('details[data-step-row] > summary').click()
    expect(page_step.get_by_text('docs.example.test', exact=True)).to_be_visible()
    expect(
        page_step.get_by_text('Команда платформы описала шаги проверки результата', exact=False).first
    ).to_be_visible()
    _assert_no_raw_preview(page_step.inner_text(), where='страница')
    _shot(page, 'multistep_1440_expanded_step')

    full_button.click()
    expect(details.locator('[data-step]')).to_have_count(12, timeout=20_000)
    expect(details.locator('[data-activity-sample="true"]')).to_have_count(0)
    expect(details.locator('[data-action="collapse-activity-full"]')).to_be_visible()
    _shot(page, 'multistep_1440_full')

    memory_step = details.locator('[data-step]').filter(has_text='Поиск в памяти').last
    memory_step.locator('details[data-step-row] > summary').click()
    expect(memory_step.get_by_text('Запуск платёжного сервиса', exact=True)).to_be_visible()
    expect(memory_step.get_by_text('Развитие витрины данных', exact=True)).to_be_visible()
    expect(memory_step.get_by_text('Из памяти', exact=True)).to_be_visible()
    _assert_no_raw_preview(memory_step.inner_text(), where='память')
    _shot(page, 'multistep_memory_step')

    details.locator('[data-action="collapse-activity-full"]').click()
    expect(details.locator('[data-step]')).to_have_count(3, timeout=20_000)
    expect(details.locator('[data-activity-sample="true"]')).to_be_visible()
    bar.click()
    expect(details).to_have_js_property('open', False)

    page.emulate_media(color_scheme='dark')
    e2e._assert_color_mode(page, 'dark')
    bar.click()
    expect(details).to_have_js_property('open', True)
    _shot(page, 'multistep_1440_expanded_dark')
    page.emulate_media(color_scheme='light')
    e2e._assert_color_mode(page, 'light')

    page.set_viewport_size({'width': 390, 'height': 844})
    _scroll_transcript_top(page)
    _scroll_transcript_to_fit_answer(page)
    _shot(page, 'multistep_390_expanded')
    geometry_390 = _multistep_geometry(page)
    _assert_multistep_user_visible(geometry_390, prompt=_MULTISTEP_PROMPT, where='многошаговый 390')
    _assert_multistep_answer_visible(geometry_390)
    _assert_scroll_button_clear(geometry_390, where='многошаговый 390', require_visible=True)
    group_summary_390 = geometry_390.get('groupSummary')
    composer_390 = geometry_390.get('composer')
    heading_390 = geometry_390.get('heading')
    assert isinstance(group_summary_390, dict), geometry_390
    assert isinstance(composer_390, dict), geometry_390
    assert isinstance(heading_390, dict), geometry_390
    assert group_summary_390['top'] >= 0, geometry_390
    assert group_summary_390['bottom'] <= composer_390['top'] + 1, geometry_390
    assert heading_390['bottom'] <= composer_390['top'] + 1, geometry_390
    e2e._assert_no_horizontal_overflow(page, where='многошаговый сценарий 390')
    assert geometry_390['horizontalScroll']['documentDelta'] <= 1, geometry_390
    assert geometry_390['horizontalScroll']['transcriptDelta'] <= 1, geometry_390

    page.set_viewport_size({'width': 768, 'height': 900})
    _scroll_transcript_top(page)
    _scroll_transcript_to_fit_answer(page)
    _shot(page, 'multistep_768_expanded')
    geometry_768 = _multistep_geometry(page)
    _assert_multistep_user_visible(geometry_768, prompt=_MULTISTEP_PROMPT, where='многошаговый 768')
    _assert_multistep_answer_visible(geometry_768)
    _assert_scroll_button_clear(geometry_768, where='многошаговый 768')
    assert geometry_768['horizontalScroll']['documentDelta'] <= 1, geometry_768
    assert geometry_768['horizontalScroll']['transcriptDelta'] <= 1, geometry_768

    page.set_viewport_size({'width': 1440, 'height': 900})
    bar.click()
    expect(details).to_have_js_property('open', False)
    return {'1440_visibility': visibility, '390': geometry_390, '768': geometry_768}


#: Замер документа, основного скроллера, композера и лаунчера поддержки на текущем viewport.
_MEASURE_JS = """
() => {
  const rect = (node) => {
    if (!node) return null;
    const r = node.getBoundingClientRect();
    return {x: r.x, y: r.y, width: r.width, height: r.height, right: r.right, bottom: r.bottom};
  };
  const isVisible = (node) => {
    if (!node) return false;
    const style = window.getComputedStyle(node);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const r = node.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const doc = document.documentElement;
  const scroller = document.querySelector('[data-workspace-scroll]');
  const field = document.querySelector('[data-chat-input]');
  const card = document.querySelector('[data-composer-card]');
  const launcher = document.querySelector('[data-support-launcher]');
  const launcherVisible = isVisible(launcher);
  const launcherRect = launcherVisible ? launcher.getBoundingClientRect() : null;
  const cardRect = isVisible(card) ? card.getBoundingClientRect() : null;
  const launcherComposerOverlap = Boolean(
    launcherRect && cardRect &&
    launcherRect.left < cardRect.right && launcherRect.right > cardRect.left &&
    launcherRect.top < cardRect.bottom && launcherRect.bottom > cardRect.top,
  );
  return {
    document: {scrollWidth: doc.scrollWidth, clientWidth: doc.clientWidth},
    bodyScrollWidth: document.body ? document.body.scrollWidth : null,
    scroller: scroller ? {scrollWidth: scroller.scrollWidth, clientWidth: scroller.clientWidth} : null,
    horizontalScroll: {
      document: doc.scrollWidth > doc.clientWidth + 1,
      body: document.body ? document.body.scrollWidth > doc.clientWidth + 1 : null,
      scroller: scroller ? scroller.scrollWidth > scroller.clientWidth + 1 : null,
    },
    composer: {field: rect(field), wrapper: rect(card)},
    supportLauncher: launcherVisible
      ? {
          x: launcherRect.x,
          y: launcherRect.y,
          width: launcherRect.width,
          height: launcherRect.height,
          right: launcherRect.right,
          bottom: launcherRect.bottom,
        }
      : null,
    launcherComposerOverlap: launcherComposerOverlap,
  };
}
"""

#: Чтение кольца фокуса у активного элемента после `Tab`.
_ACTIVE_FOCUS_JS = """
() => {
  const el = document.activeElement;
  if (!el) return null;
  const tag = el.tagName.toLowerCase();
  if (tag !== 'a' && tag !== 'button') return {tag: tag};
  const style = getComputedStyle(el);
  const label = (el.getAttribute('aria-label') || el.textContent || '').replace(/\\s+/g, ' ').trim();
  return {
    tag: tag,
    label: label.slice(0, 60),
    outlineStyle: style.outlineStyle,
    outlineWidth: style.outlineWidth,
    boxShadow: style.boxShadow,
  };
}
"""

#: Кольцо поля композера, его Radix-обёртки и карточки: рамку и тень рисует карточка.
_COMPOSER_FOCUS_JS = """
() => {
  const field = document.querySelector('[data-chat-input]');
  if (!field) return null;
  const read = (node) => {
    if (!node) return null;
    const style = getComputedStyle(node);
    return {
      borderColor: style.borderColor,
      boxShadow: style.boxShadow,
      outlineStyle: style.outlineStyle,
      outlineWidth: style.outlineWidth,
    };
  };
  const root = field.closest('.rt-TextAreaRoot') || field;
  const card = field.closest('[data-composer-card]') || document.querySelector('[data-composer-card]');
  return {field: read(field), wrapper: read(root), card: read(card)};
}
"""


def _tab_focus_samples(page: Page, *, limit: int = 6) -> list[dict[str, Any]]:
    """Собрать кольца фокуса ссылок и кнопок при проходе клавишей `Tab`.

    Фокус наводится реальным `Tab`, а не `.focus()`: псевдокласс `:focus-visible`
    зависит от способа фокусировки, и программный вызов дал бы другой стиль.
    """
    page.evaluate('() => { if (document.activeElement instanceof HTMLElement) document.activeElement.blur(); }')
    samples: list[dict[str, Any]] = []
    for _ in range(24):
        page.keyboard.press('Tab')
        info = page.evaluate(_ACTIVE_FOCUS_JS)
        if isinstance(info, dict) and info.get('tag') in {'a', 'button'}:
            samples.append(info)
            if len(samples) >= limit:
                break
    return samples


def _composer_focus(page: Page) -> dict[str, Any] | None:
    """Прочитать стили поля, Radix-обёртки и карточки после клика: видно ли кольцо фокуса."""
    field = page.locator('[data-chat-input]')
    with contextlib.suppress(Exception):
        if field.count() == 0 or not field.first.is_visible():
            return None
        field.first.click()
        result = page.evaluate(_COMPOSER_FOCUS_JS)
        return result if isinstance(result, dict) else None
    return None


def _capture_widths(page: Page, conversation_id: str) -> list[dict[str, Any]]:
    """Снять экраны на всех ширинах и замерить layout."""
    screens: tuple[tuple[str, str], ...] = (
        ('today', f'{e2e._BASE_URL}/today'),
        ('chat', f'{e2e._BASE_URL}/chat/{conversation_id}'),
    )
    entries: list[dict[str, Any]] = []
    for width in WIDTHS:
        page.set_viewport_size({'width': width, 'height': WIDTH_HEIGHT})
        for name, url in screens:
            page.goto(url, wait_until='domcontentloaded')
            _wait_screen(page, name)
            _shot(page, f'{name}_{width}')
            measured = page.evaluate(_MEASURE_JS)
            entries.append(
                {
                    'width': width,
                    'screen': name,
                    **measured,
                    'tab_focus': _tab_focus_samples(page),
                    'composer_focus': _composer_focus(page),
                }
            )
    return entries


def _write_geometry(entries: list[dict[str, Any]], *, multistep: dict[str, Any]) -> None:
    """Записать замеры рядом со скриншотами."""
    payload = {
        'widths': list(WIDTHS),
        'height': WIDTH_HEIGHT,
        'screens': ['today', 'chat'],
        'entries': entries,
        'multistep_visibility': multistep,
    }
    (OUT / 'geometry.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def main() -> None:
    """Снять все экраны, замеры и погасить стек."""
    try:
        _harness.require_e2e_plain_dsn()
    except (_harness.e2e_db.E2EDatabaseConfigError, RuntimeError) as exc:
        raise SystemExit(f'capture-ui: {exc}') from None
    OUT.mkdir(parents=True, exist_ok=True)
    e2e._cleanup_database()
    # Медленный запуск живёт минуту: кадр `running` в чате и истории должен
    # успеть сняться до финала, а не зависеть от скорости машины.
    previous_slow = os.environ.get('SISYPHUS_E2E_SLOW_SECONDS')
    previous_capture = os.environ.get('SISYPHUS_E2E_CAPTURE_UI')
    os.environ['SISYPHUS_E2E_SLOW_SECONDS'] = '60'
    os.environ['SISYPHUS_E2E_CAPTURE_UI'] = '1'
    db_name = _harness.database_name(e2e._plain_dsn())
    try:
        with _harness.session_lock(port=_harness.DEFAULT_PORT, db_name=db_name):
            e2e._cleanup_database()
            try:
                with (
                    _harness.stack_processes(),
                    sync_playwright() as playwright,
                    _harness.open_page(playwright, nodeid='capture-ui') as (_browser, _context, page, _errors),
                ):
                    _capture_login(page)
                    e2e._login(page)
                    _capture_sections(page)
                    conversation_id = _capture_chat_states(page)
                    _capture_chat_dark_portals(page)
                    _capture_history_states(page)
                    multistep = _capture_multistep_states(page)
                    _write_geometry(_capture_widths(page, conversation_id), multistep=multistep)
            finally:
                e2e._cleanup_database()
    finally:
        if previous_slow is None:
            os.environ.pop('SISYPHUS_E2E_SLOW_SECONDS', None)
        else:
            os.environ['SISYPHUS_E2E_SLOW_SECONDS'] = previous_slow
        if previous_capture is None:
            os.environ.pop('SISYPHUS_E2E_CAPTURE_UI', None)
        else:
            os.environ['SISYPHUS_E2E_CAPTURE_UI'] = previous_capture


if __name__ == '__main__':
    main()
