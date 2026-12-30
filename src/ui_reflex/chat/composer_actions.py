"""Действия композера: скрепка, микрофон и выбор контекста хода.

Состояние берётся из `FeatureConfig` (`off | soon | on`). Вложение файла пока
не имеет контракта «файл как контекст чата», поэтому скрепка остаётся `soon` и
объясняет себя подсказкой.

Микрофон работает без серверного события: запись, отправку на распознавание и
вставку текста делает `assets/mic.js`. Поэтому кнопка включается не наличием
`Eventhandler`, а признаком `client_driven`: серверный обработчик ей не нужен, и
без этого признака работающая кнопка выглядела бы выключенной.

`aria-disabled`, а не `disabled`: выключенная нативно кнопка выпадает из
tab-порядка, и тогда причину недоступности нельзя ни прочитать, ни навести.

`ComposerContextState` — mixin диалога: прикреплённый к черновику объект и
подтверждённые объекты платформы для меню «Контекст». Серверного поля
прикрепления в команде хода нет, поэтому выбор остаётся UI-подсказкой; он не
блокирует очередь, fork и повтор. Текстовые вложения — отдельный контракт.
"""

from __future__ import annotations

from typing import Any, cast

import reflex as rx

from src.application.errors import SPEECH_REJECTED_CODES
from src.application.events import RunStatus
from src.application.runs.queue import QUEUEABLE_RUN_STATUSES
from src.infrastructure.config.features import FeatureConfig, FeatureState
from src.infrastructure.config.speech import (
    DEFAULT_RECORDING_MIME,
    PREFERRED_RECORDING_MIME,
    SpeechConfig,
)
from src.infrastructure.logging import get_logger
from src.ui_reflex.chat.composer_guards import composer_send_block_key
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import ICONS, RADII, SIZES
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import DEFAULT_LOCALE, resolve, t

__all__ = ['ComposerContextState', 'composer_action', 'composer_actions', 'mic_status']

_log = get_logger(__name__)

#: Допустимые виды прикреплённого контекста: чужой вид не создаёт чип.
_CONTEXT_KINDS = frozenset({'goal'})

#: Статусы запуска, при которых работает очередь сообщений (без вложений).
_QUEUEABLE_STATUSES: frozenset[str] = frozenset(status.value for status in QUEUEABLE_RUN_STATUSES)

#: Сколько подтверждённых объектов показывать в меню композера.
CONTEXT_OPTION_LIMIT = 20


class ComposerContextState(rx.State, mixin=True):
    """Контекст хода в композере: выбранный объект и доступные ссылки."""

    #: Подтверждённые объекты платформы с нейтральной ссылкой `context_ref`.
    context_options: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    #: Объект, выбранный в меню контекста: чип-подсказка черновика.
    attached_context_kind: str = ''
    attached_context_id: str = ''
    attached_context_label: str = ''

    @rx.var
    def has_context_attachment(self) -> bool:
        """Есть ли выбранный контекст к следующему ходу."""
        return self.attached_context_label != ''

    @rx.var
    def has_context_options(self) -> bool:
        """Есть ли подтверждённые объекты для меню контекста."""
        return bool(self.context_options)

    @rx.var(
        cache=True,
        auto_deps=False,
        deps=['chat_attachments', 'has_fork_draft', 'status'],
    )
    def context_send_blocked(self) -> bool:
        """Заблокирована ли отправка с прикреплёнными текстовыми файлами."""
        return bool(
            composer_send_block_key(
                self,
                queueable_statuses=_QUEUEABLE_STATUSES,
                accepted_status=RunStatus.ACCEPTED.value,
            )
        )

    @rx.var(
        cache=True,
        auto_deps=False,
        deps=['chat_attachments', 'has_fork_draft', 'status', 'locale'],
    )
    def context_send_hint(self) -> str:
        """Причина блокировки отправки с прикреплёнными текстовыми файлами."""
        key = composer_send_block_key(
            self,
            queueable_statuses=_QUEUEABLE_STATUSES,
            accepted_status=RunStatus.ACCEPTED.value,
        )
        locale = str(getattr(self, 'locale', DEFAULT_LOCALE) or DEFAULT_LOCALE)
        return resolve(key, locale) if key else ''

    @rx.event
    def attach_context(self, kind: str, item_id: str, label: str) -> None:
        """Закрепить объект как подсказку к следующему ходу.

        Серверного поля прикрепления в команде хода нет, поэтому чип остаётся
        локальной подсказкой черновика: текст хода и полномочия запуска он не
        меняет. Недопустимый вид или пустые значения чип не создают.
        """
        normalized_id = str(item_id or '').strip()
        normalized_label = str(label or '').strip()
        if kind not in _CONTEXT_KINDS or not normalized_id or not normalized_label:
            return
        self.attached_context_kind = kind
        self.attached_context_id = normalized_id
        self.attached_context_label = normalized_label

    @rx.event
    def clear_context(self) -> None:
        """Снять прикреплённый контекст с черновика."""
        self.attached_context_kind = ''
        self.attached_context_id = ''
        self.attached_context_label = ''

    def reset_composer_context(self) -> None:
        """Сбросить выбор и список объектов при смене или утрате пользователя."""
        self.context_options = []
        self.attached_context_kind = ''
        self.attached_context_id = ''
        self.attached_context_label = ''

    @rx.event
    async def refresh_context_options(self, is_open: bool) -> None:
        """Перечитать подтверждённые объекты платформы при открытии меню.

        Источник — существующий прикладной запрос целей: объект попадает в меню
        только при заполненной нейтральной ссылке `context_ref`, без доменных
        сущностей и без нового серверного поля.
        """
        if not is_open:
            return
        from src.bootstrap import get_app_container  # noqa: PLC0415 - тяжёлый composition root
        from src.ui_reflex.workspace.support import ensure_principal  # noqa: PLC0415 - разрыв цикла импортов

        user_id = await ensure_principal(self)
        if user_id is None:
            return
        container = get_app_container()
        query = getattr(container, 'list_goals_query', None)
        if query is None:
            self.context_options = []
            return
        try:
            goals = await query.execute(user_id=user_id, limit=CONTEXT_OPTION_LIMIT)
        except Exception as exc:  # noqa: BLE001 - меню контекста не должно ронять чат
            _log.warning('reflex: объекты контекста не прочитаны', extra={'error_type': type(exc).__name__})
            self.context_options = []
            return
        self.context_options = [
            {
                'context_ref': str(goal.context_ref or '').strip(),
                'title': str(goal.title or ''),
            }
            for goal in goals
            if str(goal.context_ref or '').strip()
        ]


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
_MIC_STATUS_STRINGS: tuple[tuple[str, str], ...] = (
    ('data-mic-recording', 'chat.composer.mic_recording'),
    ('data-mic-transcribing', 'chat.composer.mic_transcribing'),
    ('data-mic-denied', 'chat.composer.mic_denied'),
    ('data-mic-failed', 'chat.composer.mic_failed'),
)

#: Код отказа речи → суффикс data-атрибута и ключ i18n; коды записи сверяются с
#: каноническим `SPEECH_REJECTED_CODES`, чтобы разметка не отстала от контракта.
_MIC_SPEECH_FAILURES: dict[str, tuple[str, str]] = {
    'unsupported_audio': ('data-mic-unsupported', 'chat.composer.mic_unsupported'),
    'too_large': ('data-mic-too-large', 'chat.composer.mic_too_large'),
    'too_long': ('data-mic-too-long', 'chat.composer.mic_too_long'),
    'empty_audio': ('data-mic-empty-audio', 'chat.composer.mic_empty_audio'),
    'empty_transcript': ('data-mic-empty-transcript', 'chat.composer.mic_empty_transcript'),
}

#: Прочие отказы маршрута `/api/transcribe` вне `SpeechRejectedError`.
_MIC_OTHER_FAILURES: tuple[tuple[str, str, str], ...] = (
    ('speech_unavailable', 'data-mic-unavailable', 'chat.composer.mic_unavailable'),
    ('unauthenticated', 'data-mic-auth-required', 'chat.composer.mic_auth_required'),
    ('csrf_rejected', 'data-mic-csrf', 'chat.composer.mic_csrf'),
)

#: Код отказа `/api/transcribe` → атрибут подписи и ключ i18n; JS читает
#: `data-mic-error-<code>`, чтобы не дублировать таблицу в ассете.
_MIC_FAILURES: tuple[tuple[str, str, str], ...] = (
    *((code, *_MIC_SPEECH_FAILURES[code]) for code in sorted(SPEECH_REJECTED_CODES)),
    *_MIC_OTHER_FAILURES,
)

#: Все подписи записи: статусы и отказы в одном списке атрибутов.
_MIC_STRINGS: tuple[tuple[str, str], ...] = (
    *_MIC_STATUS_STRINGS,
    *((attribute, key) for _, attribute, key in _MIC_FAILURES),
)

#: Машинный код → имя атрибута подписи; используется в разметке.
_MIC_FAILURE_ATTRS: dict[str, str] = {code: attribute for code, attribute, _ in _MIC_FAILURES}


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
        attrs['data-mic-mime-type'] = PREFERRED_RECORDING_MIME
        attrs['data-mic-fallback-mime'] = DEFAULT_RECORDING_MIME
        attrs.update({f'data-mic-error-{code}': attribute for code, attribute in _MIC_FAILURE_ATTRS.items()})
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
