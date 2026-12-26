"""JS-контракт ленты: один владелец скролла, прижатие и уважение к reduced-motion.

Контейнер даёт `rx.auto_scroll`, поэтому скрипт не заводит второй наблюдатель за
высотой и не считает скролл документа: он работает только с узлом транскрипта.
Скрипт — часть контракта (селекторы и атрибуты), поэтому проверяется по тексту,
как и остальные `assets/*.js`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.ui_reflex.chat.components import _transcript
from src.ui_reflex.chat.share_components import _transcript as _shared_transcript

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = (_ROOT / 'assets' / 'transcript.js').read_text(encoding='utf-8')
_COMPONENTS = '\n'.join(
    path.read_text(encoding='utf-8') for path in sorted((_ROOT / 'src' / 'ui_reflex' / 'chat').glob('components*.py'))
)


def _nodes(node: Any) -> list[dict[str, Any]]:
    """Плоский список узлов рендера: атрибуты живут на вложенных контейнерах."""
    if not isinstance(node, dict):
        return []
    found = [node]
    for child in node.get('children', []) or []:
        found.extend(_nodes(child))
    for branch in ('true_value', 'false_value'):
        found.extend(_nodes(node.get(branch)))
    return found


def _props(component: Any) -> list[str]:
    """Все props дерева рендера компонента."""
    return [str(prop) for node in _nodes(component.render()) for prop in node.get('props', [])]


def test_script_targets_the_same_selector_as_the_component() -> None:
    """Селектор скрипта и `custom_attrs` компонента — один и тот же атрибут."""
    assert '\'[data-transcript="true"]\'' in _SCRIPT
    assert 'data-transcript' in _COMPONENTS


def test_script_leaves_the_resize_observer_to_auto_scroll() -> None:
    """Второй `ResizeObserver` дублировал бы нативное прижатие компонента."""
    assert 'new ResizeObserver' not in _SCRIPT


def _function(name: str) -> str:
    """Тело функции скрипта: до следующей функции того же уровня вложенности."""
    marker = f'function {name}('
    start = _SCRIPT.index(marker) + len(marker)
    end = _SCRIPT.find('\n  function ', start)
    return _SCRIPT[start:] if end == -1 else _SCRIPT[start:end]


def test_reply_action_survives_missing_transcript() -> None:
    """Узла может не быть до гидратации и после смены раздела: действие не падает.

    `glideToBottom` не имеет права разыменовывать `null`, а явное действие
    обязано сначала подхватить текущий узел, иначе прокрутка уходит в прошлый.
    """
    glide = _function('glideToBottom')
    pin = _function('pinAndGlide')

    assert 'if (!transcript) return;' in glide
    assert 'if (!transcript) return;' in pin
    assert pin.index('sync()') < pin.index('glideToBottom(transcript)')


def test_script_pins_on_own_input_and_send() -> None:
    """Новый ввод снова включает прижатие: у `rx.auto_scroll` такого правил нет."""
    assert 'data-chat-input' in _SCRIPT
    assert 'data-action="send"' in _SCRIPT
    assert 'data-action="queue"' in _SCRIPT
    assert 'pinned = true' in _SCRIPT


def test_script_does_not_pull_the_reader_out_of_history() -> None:
    """Порог у низа — единственное условие автопрокрутки: иначе чтение выдёргивается."""
    assert 'STICK_THRESHOLD_PX' in _SCRIPT
    assert 'distanceToBottom(transcript) <= STICK_THRESHOLD_PX' in _SCRIPT


def test_script_batches_mutations_into_one_frame() -> None:
    """Дельты идут потоком: реакция на мутацию батчится в `requestAnimationFrame`."""
    assert 'requestAnimationFrame' in _SCRIPT
    assert 'new MutationObserver(schedule)' in _SCRIPT


def test_script_respects_reduced_motion() -> None:
    """При `prefers-reduced-motion` переход мгновенный."""
    assert 'prefers-reduced-motion: reduce' in _SCRIPT
    assert 'reducedMotion.matches' in _SCRIPT


def test_script_masks_only_the_active_answer() -> None:
    """Сглаживается один потоковый пузырь: селектор совпадает с разметкой."""
    assert '\'[data-message="assistant"][data-streaming="true"] [data-message-text]\'' in _SCRIPT
    assert 'data-streaming' in _COMPONENTS


def test_script_masks_text_nodes_without_touching_structure() -> None:
    """Маска меняет только `nodeValue`: markdown-структура не пересобирается."""
    assert 'createTreeWalker' in _SCRIPT
    assert 'new WeakMap()' in _SCRIPT
    assert 'nodeValue' in _SCRIPT
    assert 'innerHTML' not in _SCRIPT


def test_script_checks_reduced_motion_before_masking() -> None:
    """При reduced-motion маска не запускается: проверка стоит до записи в DOM."""
    mask = _function('maskStreaming')

    assert 'reducedMotion.matches' in mask
    assert mask.index('reducedMotion.matches') < mask.index('paint(')


def test_script_copy_reads_full_text_between_restore_and_paint() -> None:
    """Копирование отдаёт полный текст: restore → чтение → paint в одном задании."""
    body = _function('answerText')

    assert body.index('restore(') < body.index('innerText')
    assert body.index('innerText') < body.index('paint(')


def test_script_confirms_copy_with_transient_title_and_state() -> None:
    """Копирование подтверждается атрибутом, CSS-состоянием и подписью i18n."""
    blocks = (_ROOT / 'src' / 'ui_reflex' / 'blocks' / 'chat.py').read_text(encoding='utf-8')
    css = (_ROOT / 'assets' / 'motion.css').read_text(encoding='utf-8')

    assert 'data-copied-label' in blocks
    assert 'chat.copied' in blocks
    assert "getAttribute('data-copied-label')" in _SCRIPT
    assert "setAttribute('title'" in _SCRIPT
    assert '[data-answer-action="copy"][data-copied="true"]' in css


def test_script_labels_code_copy_from_answer_copy_action() -> None:
    """Fenced-код получает локализованное имя без хука состояния в карте markdown."""
    labels = _function('syncCodeCopyLabels')

    assert 'syncCodeCopyLabels()' in _function('sync')
    assert '[data-code-copy="true"]' in labels
    assert "closest('[data-message]')" in labels
    assert '\'[data-answer-action="copy"]\'' in labels
    assert "getAttribute('aria-label')" in labels
    assert "setAttribute('aria-label', label)" in labels


def test_script_restarts_copy_mark_instead_of_racing_timers() -> None:
    """Повторное копирование снимает прошлый таймер, а не оставляет его гонку."""
    mark = _function('markCopied')
    clicks = _SCRIPT[_SCRIPT.index("document.addEventListener('click'") :]

    assert 'node.copyResetTimer' in mark
    assert mark.index('clearTimeout') < mark.index('setTimeout')
    assert 'markCopied(copy, copied)' in clicks


def test_script_toggles_unpinned_attribute_for_the_bottom_button() -> None:
    """Откреплённый скролл помечает ленту, а кнопка возвращает прижатие."""
    scroll = _function('onScroll')
    clicks = _SCRIPT[_SCRIPT.index("document.addEventListener('click'") :]
    css = (_ROOT / 'assets' / 'motion.css').read_text(encoding='utf-8')

    assert "setAttribute('data-unpinned', 'true')" in _function('setUnpinned')
    assert 'setUnpinned(transcript, !pinned)' in scroll
    assert 'data-transcript-action="bottom"' in clicks
    bottom_branch = clicks[clicks.index('data-transcript-action="bottom"') :]
    assert 'pinAndGlide(bottom)' in bottom_branch
    assert '[data-transcript][data-unpinned="true"] ~ [data-transcript-action="bottom"]' in css


def test_script_tracks_all_surfaces_and_scopes_explicit_actions() -> None:
    """Основной чат и виджет поддержки имеют отдельные ленты и скролл-состояние."""
    sync = _function('sync')

    assert 'querySelectorAll(TRANSCRIPT)' in sync
    assert 'transcriptStates' in _SCRIPT
    assert 'transcriptFor(target)' in _function('pinAndGlide')
    assert "'[data-chat-surface]'" in _SCRIPT
    assert 'surface.querySelector(TRANSCRIPT)' in _function('transcriptFor')
    assert 'transcripts.some(' in _function('insideTranscript')


def test_script_has_no_interval_and_plans_frames_only_for_streaming() -> None:
    """Сглаживание — только rAF; без потокового пузыря кадр не планируется."""
    assert 'setInterval' not in _SCRIPT
    schedule = _function('scheduleStream')

    assert 'streamFrame' in schedule
    assert 'streamNodes' in schedule
    assert 'requestAnimationFrame' in schedule


def test_script_keeps_a_small_buffer_and_catches_up() -> None:
    """Скорость адаптивна: буфер ~200 мс и догон накопленного отставания."""
    assert 'BUFFER_MS' in _SCRIPT
    assert 'CATCHUP_S' in _SCRIPT
    assert 'MAX_CATCHUP_FACTOR' in _SCRIPT
    tick = _function('tick')

    assert 'rate' in tick
    assert 'backlog' in tick


def test_working_transcript_is_an_auto_scroll_container() -> None:
    """Рабочая лента — контейнер компонента, а собственного `overflowY` нет."""
    props = _props(_transcript())

    assert any('["overflow"] : "auto"' in prop for prop in props), props
    assert all('overflowY' not in prop for prop in props)


def test_read_only_transcript_does_not_match_the_pin_selector() -> None:
    """Срез по ссылке не получает прижатие: у него свой маркер узла."""
    props = ' '.join(_props(_shared_transcript()))

    assert '"data-transcript":"readonly"' in props
    assert '"data-transcript":"true"' not in props
