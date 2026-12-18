"""Микрофон и скрепка: видны, объяснены и не притворяются работающими."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.infrastructure.config.features import FeatureState
from src.ui_reflex.chat import composer_actions as module

if TYPE_CHECKING:
    import pytest

_ROOT = Path(__file__).resolve().parents[3]


@dataclass
class _Features:
    """Подмена загруженного `FeatureConfig` в тестах состояния."""

    composer_attach: FeatureState
    composer_mic: FeatureState


def _render(monkeypatch: pytest.MonkeyPatch, state: FeatureState, **handlers: Any) -> str:
    """Отрендерить действия при заданном состоянии обеих фич."""
    monkeypatch.setattr(module, 'FEATURES', _Features(composer_attach=state, composer_mic=state))
    return json.dumps(module.composer_actions(**handlers).render(), ensure_ascii=False).replace('\\"', '"')


def test_both_actions_are_visible_and_inactive_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """`soon` показывает оба действия, но с `aria-disabled`, а не `disabled`."""
    tree = _render(monkeypatch, FeatureState.SOON)

    assert '"data-composer-action":"attach"' in tree
    assert '"data-composer-action":"mic"' in tree
    assert tree.count('"aria-disabled":"true"') == 2
    # Нативная блокировка убрала бы кнопку из tab-порядка и спрятала причину.
    assert 'disabled:true' not in tree


def test_off_removes_actions_entirely(monkeypatch: pytest.MonkeyPatch) -> None:
    """`off` убирает действие: это аварийное скрытие, а не «скоро»."""
    tree = _render(monkeypatch, FeatureState.OFF)

    assert 'data-composer-action' not in tree


def test_on_activates_only_the_action_that_is_implemented(monkeypatch: pytest.MonkeyPatch) -> None:
    """`on` включает реализованное: микрофон работает в браузере, скрепка — нет."""
    tree = _render(monkeypatch, FeatureState.ON)

    mic_at = tree.index('"data-composer-action":"mic"')
    attach_at = tree.index('"data-composer-action":"attach"')
    assert '"aria-disabled":"false"' in tree[max(0, mic_at - 600) : mic_at + 600]
    assert '"aria-disabled":"true"' in tree[max(0, attach_at - 600) : attach_at + 600]
    assert tree.count('"aria-disabled":"false"') == 1


def test_mic_carries_labels_for_the_browser_script(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подписи записи и ошибок приходят из каталога, а не из ассета."""
    tree = _render(monkeypatch, FeatureState.ON)

    for marker in (
        'data-mic-recording',
        'data-mic-transcribing',
        'data-mic-denied',
        'data-mic-failed',
        'data-mic-unavailable',
        'data-mic-stop-label',
    ):
        assert marker in tree, marker


def test_mic_status_is_a_polite_live_region() -> None:
    """Состояние записи объявляется, не перебивая ответ ассистента."""
    tree = json.dumps(module.mic_status().render(), ensure_ascii=False).replace('\\"', '"')

    assert '"data-mic-status":"true"' in tree
    assert '"aria-live":"polite"' in tree


def test_on_with_handler_activates_action(monkeypatch: pytest.MonkeyPatch) -> None:
    """Когда обработчик передан, действие становится доступным."""
    import reflex as rx  # noqa: PLC0415 - нужен только этой проверке

    tree = _render(monkeypatch, FeatureState.ON, on_mic=rx.redirect('/today'))

    assert '"data-composer-action":"mic"' in tree
    assert '"aria-disabled":"false"' in tree


def test_composer_controls_share_one_row_below_the_field() -> None:
    """Поле отдельно, действия — одной строкой: скрепка, контекст, параметры, микрофон, отправка."""
    source = (_ROOT / 'src' / 'ui_reflex' / 'chat' / 'composer.py').read_text(encoding='utf-8')

    form = source[source.index('rx.cond(state.has_outbox') :]
    assert form.index('_composer_field(state=state)') < form.index('_composer_footer(state=state')

    footer = source[source.index('def _composer_footer(') :]
    footer = footer[: footer.index('def _outbox(')]
    order = [
        footer.index("composer_action('attach')"),
        footer.index('_context_chip(compact=compact, state=state)'),
        footer.index('_mode_menu(show_label=not compact, state=state)'),
        footer.index("composer_action('mic')"),
        footer.index('_submit_slot(state=state)'),
    ]
    assert order == sorted(order)
    # Микрофон левее отправки: основное действие остаётся крайним справа.
    assert footer.index("composer_action('mic')") < footer.index('_submit_slot(state=state)')


def test_mic_recording_limit_comes_from_speech_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Предел записи один: ассет читает его из разметки, а не держит свой."""
    from src.infrastructure.config.speech import SpeechConfig  # noqa: PLC0415 - точечная проверка

    monkeypatch.setattr(module, 'FEATURES', _Features(FeatureState.ON, FeatureState.ON))
    monkeypatch.setattr(module, 'SPEECH', SpeechConfig(max_audio_seconds=42.0))
    tree = json.dumps(module.composer_actions().render(), ensure_ascii=False).replace('\\"', '"')

    assert '"data-mic-max-seconds":"42"' in tree
