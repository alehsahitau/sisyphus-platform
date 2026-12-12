"""Действия композера: скрепка и микрофон.

Состояние берётся из `FeatureConfig` (`off | soon | on`). Вложение файла пока
не имеет контракта «файл как контекст чата», поэтому скрепка остаётся `soon` и
объясняет себя подсказкой.

Микрофон работает без серверного события: запись, отправку на распознавание и
вставку текста делает `assets/mic.js`. Поэтому кнопка включается не наличием
`Eventhandler`, а признаком `client_driven`: серверный обработчик ей не нужен, и
без этого признака работающая кнопка выглядела бы выключенной.

`aria-disabled`, а не `disabled`: выключенная нативно кнопка выпадает из
tab-порядка, и тогда причину недоступности нельзя ни прочитать, ни навести.
"""

from __future__ import annotations

from typing import Any, cast

import reflex as rx

from src.infrastructure.config.features import FeatureConfig, FeatureState
from src.infrastructure.config.speech import SpeechConfig
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import ICONS, RADII, SIZES
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['composer_action', 'composer_actions', 'mic_status']

#: Решение поставки: что уже обещано пользователю. Читается один раз на импорт.
FEATURES = FeatureConfig.load()

#: Предел записи совпадает с `speech.max_audio_seconds`: дольше сервер отклонит
#: запись, и пользователь потеряет уже сказанное.
SPEECH = SpeechConfig.load()

_ACTIONS: tuple[tuple[str, str, str], ...] = (
    ('paperclip', 'chat.composer.attach', 'attach'),
    ('mic', 'chat.composer.mic', 'mic'),
)

#: Действия, которые целиком живут в браузере: серверный обработчик не нужен.
_CLIENT_DRIVEN: frozenset[str] = frozenset({'mic'})

#: Подписи и сообщения для `mic.js`: он не умеет читать каталог i18n.
_MIC_STRINGS: tuple[tuple[str, str], ...] = (
    ('data-mic-recording', 'chat.composer.mic_recording'),
    ('data-mic-transcribing', 'chat.composer.mic_transcribing'),
    ('data-mic-denied', 'chat.composer.mic_denied'),
    ('data-mic-failed', 'chat.composer.mic_failed'),
    ('data-mic-unavailable', 'chat.composer.mic_unavailable'),
)


def _action(icon: str, label_key: str, action: str, state: FeatureState, handler: Any | None) -> rx.Component:
    """Собрать действие композера: активное при `on` и доступном исполнении."""
    client_driven = action in _CLIENT_DRIVEN
    enabled = state is FeatureState.ON and (handler is not None or client_driven)
    attrs: dict[str, Any] = {
        'data-composer-action': action,
        'aria-disabled': 'false' if enabled else 'true',
    }
    if action == 'mic' and enabled:
        # Подписи живут в разметке: JS не знает локаль, а дублировать каталог
        # в ассете значило бы держать второй источник текстов.
        attrs.update({name: t(key) for name, key in _MIC_STRINGS})
        attrs['data-mic-stop-label'] = t('chat.composer.mic_stop')
        attrs['data-mic-start-label'] = t(label_key)
        attrs['data-mic-max-seconds'] = str(int(SPEECH.max_audio_seconds))
    button = rx.button(
        rx.icon(icon, size=ICONS.md),
        type='button',
        on_click=handler,
        aria_label=t(label_key),
        custom_attrs=attrs,
        variant='ghost',
        min_width=SIZES.touch_min,
        min_height=SIZES.touch_min,
        padding='0',
        # Ghost-вариант Radix компенсирует padding отрицательным margin: без
        # обнуления пресс-таргеты 44 px в потоке занимают 28 px и перекрывают
        # друг друга и поле ввода.
        margin='0',
        flex_shrink='0',
        border_radius=RADII.control,
        background='transparent',
        color=TOKENS.text_secondary if enabled else TOKENS.text_muted,
        cursor='pointer' if enabled else 'not-allowed',
        _focus_visible=focus_outline(),
    )
    # Подсказка объясняет причину: у неактивного действия её больше неоткуда взять.
    return cast(
        'rx.Component',
        rx.tooltip(button, content=t(label_key if enabled else 'chat.composer.soon'), side='top'),
    )


def composer_action(action: str, *, on_click: Any | None = None) -> rx.Component:
    """Одно действие композера по имени.

    Args:
        action: `attach` (скрепка) или `mic` (микрофон).
        on_click: Серверный обработчик; микрофону он не нужен.

    Raises:
        KeyError: Неизвестное действие: опечатка не должна молча исчезать.

    Returns:
        Кнопка с тултипом или пустой фрагмент, если действие выключено (`off`).
    """
    by_name = {name: (icon, key) for icon, key, name in _ACTIONS}
    icon, label_key = by_name[action]
    state = FEATURES.composer_attach if action == 'attach' else FEATURES.composer_mic
    if state is FeatureState.OFF:
        return cast('rx.Component', rx.fragment())
    return _action(icon, label_key, action, state, on_click)


def mic_status() -> rx.Component:
    """Живая строка состояния записи: её заполняет `assets/mic.js`.

    `aria-live="polite"`: запись и распознавание длятся секунды, и состояние
    нужно объявлять, не перебивая ответ ассистента. Пустой элемент скрыт, чтобы
    не занимать место в строке действий.
    """
    return cast(
        'rx.Component',
        rx.el.span(
            '',
            role='status',
            aria_live='polite',
            custom_attrs={'data-mic-status': 'true'},
            font_size='inherit',
            color=TOKENS.text_muted,
            style={'display': 'none'},
        ),
    )


def composer_actions(
    *,
    on_attach: Any | None = None,
    on_mic: Any | None = None,
) -> rx.Component:
    """Оба действия одним рядом — для экранов, где поле и действия в одной строке.

    Args:
        on_attach: Обработчик вложения.
        on_mic: Серверный обработчик голосового ввода (микрофону не требуется).

    Returns:
        `hstack` из доступных действий или пустой фрагмент, если обе выключены.
    """
    items = [
        item
        for item in (composer_action('attach', on_click=on_attach), composer_action('mic', on_click=on_mic))
        if item is not None
    ]
    if not items:
        return cast('rx.Component', rx.fragment())
    return cast('rx.Component', rx.hstack(*items, spacing='1', align='end', flex_shrink='0'))
