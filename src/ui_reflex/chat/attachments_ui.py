"""UI-компоненты вложений чата: скрепка-поповер, предпросмотр текста и предупреждение.

Загрузка файла через `rx.upload.root` живёт внутри поповера (Radix Portal вне
`<form>`), поэтому выбор файла никогда не отправляет форму сам. Извлечённый
текст показывается пользователю прямо над полем ввода вместе с предупреждением
об отправке модели и кнопкой удаления каждого файла.
"""

from __future__ import annotations

from typing import Any, cast

import reflex as rx

from src.application.chat_attachments import (
    CHAT_ATTACHMENT_ACCEPT,
    MAX_CHAT_ATTACHMENT_BYTES,
    MAX_CHAT_ATTACHMENTS,
)
from src.infrastructure.config.features import FeatureState
from src.ui_reflex.chat import composer_actions as chat_composer_actions
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.fonts import FONT_MONO
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, LAYERS, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t

__all__ = ['CHAT_ATTACHMENT_UPLOAD_ID', 'attachment_trigger', 'attachments_preview_strip']

#: Статический идентификатор `rx.upload.root` для вложений основного чата.
CHAT_ATTACHMENT_UPLOAD_ID = 'chat-attachments-upload'


def attachment_trigger(*, state: Any) -> rx.Component:
    """Активная кнопка-скрепка с поповером безопасной загрузки файлов."""
    feature = chat_composer_actions.FEATURES.composer_attach
    if feature is FeatureState.OFF:
        return cast('rx.Component', rx.fragment())
    if feature is FeatureState.SOON:
        return chat_composer_actions.composer_action('attach')

    trigger_btn = rx.button(
        rx.icon('paperclip', size=ICONS.md),
        type='button',
        aria_label=t('chat.attachments.button_label'),
        title=t('chat.attachments.button_label'),
        custom_attrs={
            'data-composer-action': 'attach',
            'data-attachment-trigger': 'true',
            'aria-disabled': 'false',
        },
        variant='ghost',
        min_width=SIZES.touch_min,
        min_height=SIZES.touch_min,
        padding='0',
        margin='0',
        flex_shrink='0',
        border_radius=RADII.control,
        background='transparent',
        color=rx.cond(state.has_chat_attachments, TOKENS.accent_text, TOKENS.text_secondary),
        cursor='pointer',
        _hover={'background': TOKENS.surface_muted_bg},
        _focus_visible=focus_outline(),
    )

    dropzone = rx.upload.root(
        rx.vstack(
            rx.icon('upload', size=ICONS.md, color=TOKENS.accent_text),
            rx.text(
                t('chat.attachments.drop_hint'),
                font_size=TYPE.body_sm,
                weight='medium',
                color=TOKENS.text_primary,
                text_align='center',
                white_space='normal',
            ),
            spacing='1',
            align='center',
            justify='center',
            width='100%',
            padding=SPACE.gap_md,
            border=f'{BORDERS.hairline} dashed {TOKENS.border_control}',
            border_radius=RADII.control,
            background=TOKENS.surface_muted_bg,
            cursor='pointer',
            _hover={'border_color': TOKENS.accent_solid},
        ),
        id=CHAT_ATTACHMENT_UPLOAD_ID,
        accept=cast('Any', CHAT_ATTACHMENT_ACCEPT),
        multiple=True,
        max_files=MAX_CHAT_ATTACHMENTS,
        max_size=MAX_CHAT_ATTACHMENT_BYTES,
        on_drop=state.upload_chat_attachments(rx.upload_files(upload_id=CHAT_ATTACHMENT_UPLOAD_ID)),
        on_drop_rejected=state.handle_chat_attachment_rejected,
        custom_attrs={'data-attachment-dropzone': 'true'},
        width='100%',
        padding='0',
        border='none',
    )

    popover_body = rx.popover.content(
        rx.vstack(
            rx.text(
                t('chat.attachments.popover_title'),
                font_size=TYPE.meta,
                weight='medium',
                color=TOKENS.text_primary,
            ),
            dropzone,
            rx.text(
                t('chat.attachments.formats_hint'),
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='normal',
            ),
            rx.text(
                t('chat.attachments.no_vision_note'),
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='normal',
                custom_attrs={'data-attachment-no-vision': 'true'},
            ),
            rx.cond(
                state.attachment_error != '',
                rx.text(
                    state.attachment_error,
                    font_size=TYPE.micro,
                    color=TOKENS.danger_text,
                    white_space='normal',
                    role='alert',
                    custom_attrs={'data-attachment-error': 'true'},
                ),
            ),
            spacing='2',
            align_items='start',
            width='100%',
        ),
        side='top',
        align='start',
        width=COMPONENTS.popover_width,
        z_index=LAYERS.popover,
        padding=SPACE.gap_sm,
        background=TOKENS.surface_card,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.card,
        box_shadow=ELEVATION.card,
        custom_attrs={'data-attachment-popover': 'true', 'aria-label': t('chat.attachments.popover_title')},
    )

    return cast(
        'rx.Component',
        rx.popover.root(
            rx.popover.trigger(trigger_btn),
            popover_body,
        ),
    )


def _attachment_card(item: Any, *, state: Any) -> rx.Component:
    """Карточка одного вложения: метаданные, удаление и видимый предпросмотр текста."""
    return cast(
        'rx.Component',
        rx.vstack(
            rx.hstack(
                rx.icon('file-text', size=ICONS.sm, color=TOKENS.accent_text, flex_shrink='0'),
                rx.text(
                    item['filename'],
                    font_size=TYPE.meta,
                    weight='medium',
                    color=TOKENS.text_primary,
                    truncate=True,
                    min_width='0',
                    flex='1',
                ),
                rx.badge(
                    item['extension'],
                    variant='soft',
                    color_scheme='gray',
                    size='1',
                    text_transform='uppercase',
                ),
                rx.text(
                    item['size_label'],
                    font_size=TYPE.micro,
                    color=TOKENS.text_muted,
                    flex_shrink='0',
                ),
                rx.cond(
                    item['truncated'],
                    rx.badge(
                        t('chat.attachments.truncated_badge'),
                        variant='soft',
                        color_scheme='amber',
                        size='1',
                    ),
                ),
                rx.cond(
                    item['injection_flagged'],
                    rx.badge(
                        t('chat.attachments.sanitized_badge'),
                        variant='soft',
                        color_scheme='amber',
                        size='1',
                    ),
                ),
                rx.button(
                    rx.icon('x', size=ICONS.sm),
                    type='button',
                    on_click=state.remove_chat_attachment(item['id']),
                    variant='ghost',
                    color_scheme='gray',
                    color=TOKENS.text_secondary,
                    size='1',
                    aria_label=t('chat.attachments.remove'),
                    title=t('chat.attachments.remove'),
                    custom_attrs={'data-attachment-remove': 'true'},
                    margin='0',
                    padding='0',
                    min_width=SIZES.touch_compact,
                    min_height=SIZES.touch_compact,
                    flex_shrink='0',
                    _hover={'background': TOKENS.surface_card, 'color': TOKENS.text_primary},
                    _focus_visible=focus_outline(),
                ),
                spacing='2',
                align='center',
                width='100%',
                min_width='0',
            ),
            rx.text(
                t('chat.attachments.preview_label'),
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                width='100%',
            ),
            rx.box(
                rx.text(
                    item['text'],
                    font_size=TYPE.micro,
                    font_family=FONT_MONO,
                    color=TOKENS.text_secondary,
                    white_space='pre-wrap',
                    overflow_wrap='anywhere',
                    width='100%',
                ),
                width='100%',
                max_height='8.5rem',
                overflow_y='auto',
                padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
                background=TOKENS.surface_card,
                border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
                border_radius=RADII.control,
                custom_attrs={'data-attachment-preview': 'true'},
            ),
            spacing='1',
            align_items='start',
            width='100%',
            padding=SPACE.gap_xs,
            background=TOKENS.surface_muted_bg,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.control,
            custom_attrs={'data-attachment-item': 'true'},
        ),
    )


def attachments_preview_strip(*, state: Any) -> rx.Component:
    """Полоса превью прикреплённых файлов и явное предупреждение об отправке модели."""
    return cast(
        'rx.Component',
        rx.vstack(
            rx.hstack(
                rx.icon('triangle-alert', size=ICONS.sm, color=TOKENS.warning_text, flex_shrink='0'),
                rx.text(
                    t('chat.attachments.warning'),
                    font_size=TYPE.micro,
                    color=TOKENS.text_secondary,
                    white_space='normal',
                    flex='1',
                    min_width='0',
                ),
                rx.button(
                    t('chat.attachments.clear_all'),
                    type='button',
                    on_click=state.clear_chat_attachments,
                    variant='ghost',
                    color_scheme='gray',
                    size='1',
                    custom_attrs={'data-attachment-clear-all': 'true'},
                    flex_shrink='0',
                ),
                spacing='2',
                align='center',
                width='100%',
                padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
                background=TOKENS.surface_muted_bg,
                border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
                border_radius=RADII.control,
                custom_attrs={'data-attachment-warning': 'true'},
            ),
            rx.foreach(state.chat_attachments, lambda item: _attachment_card(item, state=state)),
            spacing='2',
            align_items='start',
            width='100%',
            custom_attrs={'data-chat-attachments': 'true'},
        ),
    )
