"""Контракт JS-ассетов по постоянной работе наблюдателей и опросу скрытой вкладки.

Скрипты — часть поставки и проверяются по тексту, как и остальные `assets/*.js`:
браузер и Node в unit-контуре недоступны.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.ui_reflex.workspace.components.goals import goals_content
from src.ui_reflex.workspace.components.notifications import notifications_popover
from src.ui_reflex.workspace.components.research import research_content

_ROOT = Path(__file__).resolve().parents[3]
_ASSETS = _ROOT / 'assets'


def _asset(name: str) -> str:
    return (_ASSETS / name).read_text(encoding='utf-8')


def _function(script: str, name: str) -> str:
    marker = f'function {name}('
    start = script.index(marker) + len(marker)
    end = script.find('\n  function ', start)
    return script[start:] if end == -1 else script[start:end]


def _markup(component: Any) -> str:
    return json.dumps(component.render(), default=str, ensure_ascii=False).replace('\\"', '"')


def test_transcript_ignores_own_node_writes_in_observer() -> None:
    """Собственная запись `nodeValue` не возвращается наблюдателем как внешняя."""
    script = _asset('transcript.js')

    assert 'selfWriting' not in script
    assert 'selfWrites = new WeakMap()' in script
    assert 'selfWrites.set(node, value)' in script
    own_write = _function(script, 'isOwnWrite')
    assert "record.type !== 'characterData'" in own_write
    assert 'selfWrites.get(record.target)' in own_write


def test_transcript_observer_schedules_only_relevant_transcript_mutations() -> None:
    """Кадр планируется только для реальных изменений ленты, а не всего документа."""
    script = _asset('transcript.js')
    schedule = _function(script, 'schedule')

    assert 'new MutationObserver(schedule)' in script
    assert 'isRelevant' in schedule
    assert 'if (!relevant) return;' in schedule
    assert schedule.index('if (!relevant) return;') < schedule.index('requestAnimationFrame')
    is_relevant = _function(script, 'isRelevant')
    assert "record.type === 'characterData'" in is_relevant
    assert 'insideTranscript(record.target)' in is_relevant
    assert 'transcript.contains' in _function(script, 'insideTranscript')


def test_transcript_keeps_auto_scroll_and_streaming_contract() -> None:
    """Фильтр наблюдателя не убирает прижатие, reduced-motion и сглаживание."""
    script = _asset('transcript.js')

    assert 'STICK_THRESHOLD_PX' in script
    assert 'requestAnimationFrame' in script
    assert 'prefers-reduced-motion: reduce' in script
    assert 'new ResizeObserver' not in script
    assert 'createTreeWalker' in script


def test_composer_autosize_observer_ignores_unrelated_changes() -> None:
    """Авторазмер слушает `childList`, реагирует на поле, док и соседей в панели."""
    script = _asset('composer-autosize.js')
    on_mutations = _function(script, 'onMutations')

    assert 'new MutationObserver(onMutations)' in script
    assert 'new MutationObserver(schedule)' not in script
    assert 'affectsComposer' in script
    assert 'node.matches(FIELD)' in script
    assert 'node.matches(DOCK)' in script
    assert 'insideChatPanel(record.target)' in on_mutations
    assert 'node.closest(PANEL)' in _function(script, 'insideChatPanel')


def test_composer_autosize_observer_is_scoped_to_app_root_and_skips_transcript() -> None:
    """Наблюдатель ограничен корнем приложения и не обходит ленту на мутациях."""
    script = _asset('composer-autosize.js')
    on_mutations = _function(script, 'onMutations')

    assert 'observe(document.documentElement' not in script
    assert 'APP_ROOT' in script
    assert 'document.body' in script
    assert 'observe(root, {childList: true, subtree: true})' in script
    assert "record.type !== 'childList'" in on_mutations
    assert 'insideTranscript(record.target)' in on_mutations
    assert 'node.closest(TRANSCRIPT)' in _function(script, 'insideTranscript')


def test_composer_autosize_publishes_dock_offset_after_panel_mutations() -> None:
    """Появление соседнего дока в панели пересчитывает `--sis-composer-offset`."""
    script = _asset('composer-autosize.js')
    sync = _function(script, 'sync')

    assert 'if (changed) publishDockOffset()' not in script
    assert 'publishDockOffset()' in sync
    assert 'PANEL' in script
    assert "'[data-chat-panel]'" in script


def test_composer_autosize_skips_unchanged_value_and_duplicate_refits() -> None:
    """Повторная запись того же значения не планирует пересчёт `scrollHeight`."""
    script = _asset('composer-autosize.js')

    assert 'const fitted = new WeakMap()' in script
    assert 'const pendingFit = new WeakSet()' in script
    assert 'if (!force && fitted.get(field) === value) return;' in script
    setter = script[script.index('set(value) {') :]
    assert 'const previous = descriptor.get.call(this);' in setter
    assert 'this.value !== previous' in setter
    assert 'scheduleFit(this)' in setter
    assert 'window.requestAnimationFrame(() => fit(this))' not in script


def test_composer_autosize_keeps_measurement_and_dock_contract() -> None:
    """Скрипт по-прежнему считает строки по line-height и публикует отступ дока."""
    script = _asset('composer-autosize.js')

    for marker in ('scrollHeight', 'overflowY', 'lineHeight', 'ResizeObserver', 'DOCK_OFFSET_VAR'):
        assert marker in script, marker


def test_visible_poll_script_stops_on_hidden_and_refreshes_on_return() -> None:
    """Опрос идёт таймером только на видимой вкладке и догоняет при возврате."""
    script = _asset('visible-poll.js')

    assert 'document.hidden' in script
    assert "addEventListener('visibilitychange'" in script
    assert 'window.clearInterval' in script
    assert 'window.setInterval' in script
    assert 'data-visible-poll' in script
    assert 'data-poll-interval' in script
    assert 'node.click()' in script
    on_visibility = _function(script, 'onVisibility')
    assert 'clearTimers()' in on_visibility
    assert on_visibility.index('discover()') < on_visibility.index('trigger(id)')


def test_notifications_poll_uses_visible_trigger_not_moment_timer() -> None:
    """Колокольчик оставляет скрытый триггер опроса вместо `rx.moment`."""
    source = (_ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components' / 'notifications.py').read_text(encoding='utf-8')
    markup = _markup(notifications_popover())

    assert 'rx.moment(' not in source
    assert '"data-visible-poll":"notifications"' in markup
    assert '"data-poll-interval":"60000"' in markup
    assert 'poll_notifications' in markup


def test_goals_poll_uses_visible_trigger_not_moment_timer() -> None:
    """Цели опрашиваются тем же видимым триггером с интервалом 10 секунд."""
    source = (_ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components' / 'goals.py').read_text(encoding='utf-8')
    markup = _markup(goals_content())

    assert 'rx.moment(' not in source
    assert '"data-visible-poll":"goals"' in markup
    assert '"data-poll-interval":"10000"' in markup
    assert 'poll_goals' in markup


def test_research_poll_uses_visible_trigger_not_moment_timer() -> None:
    """Исследования опрашиваются скрытым видимым триггером с интервалом 10 секунд."""
    source = (_ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components' / 'research.py').read_text(encoding='utf-8')
    markup = _markup(research_content())

    assert 'rx.moment(' not in source
    assert '"data-visible-poll":"research"' in markup
    assert '"data-poll-interval":"10000"' in markup
    assert 'poll_research' in markup


def test_visible_poll_asset_is_registered_in_app_head() -> None:
    """Скрипт подключается в `head_components`, иначе триггеры не оживут."""
    app_source = (_ROOT / 'src' / 'ui_reflex' / 'app.py').read_text(encoding='utf-8')

    assert "rx.script(src='/visible-poll.js')" in app_source
