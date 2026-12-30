"""Компоновка экрана настроек из секций."""

from __future__ import annotations

import reflex as rx

from src.ui_reflex.design.headings import eyebrow, page_lead, page_title
from src.ui_reflex.design.layout import LAYOUT, narrow_container
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.automations import (
    _automations_section,
)
from src.ui_reflex.workspace.components.helpers import (
    _notice,
)
from src.ui_reflex.workspace.components.settings_appearance import (
    _appearance_section,
    _language_section,
)
from src.ui_reflex.workspace.components.settings_common import (
    _settings_nav,
)
from src.ui_reflex.workspace.components.settings_data import (
    _data_section,
    _diagnostics_section,
    _shortcuts_section,
)
from src.ui_reflex.workspace.components.settings_llm import (
    _models_section,
)
from src.ui_reflex.workspace.components.settings_tokens import (
    _cli_tokens_section,
)


def _settings_content() -> rx.Component:
    """Раздел настроек: локальная навигация слева, короткие секции справа."""
    component: rx.Component = rx.vstack(
        rx.vstack(
            eyebrow(t('settings.eyebrow')),
            page_title(t('settings.title'), aria_label=t('settings.title')),
            page_lead(t('settings.subtitle')),
            spacing='2',
            align_items='start',
            width='100%',
        ),
        _notice(),
        rx.flex(
            _settings_nav(),
            narrow_container(
                rx.vstack(
                    _appearance_section(),
                    _language_section(),
                    _models_section(),
                    _cli_tokens_section(),
                    _automations_section(),
                    _shortcuts_section(),
                    _data_section(),
                    _diagnostics_section(),
                    spacing='6',
                    width='100%',
                    align_items='start',
                ),
                width=LAYOUT.reading_width,
            ),
            direction=rx.breakpoints(initial='column', md='row'),
            spacing='5',
            width='100%',
            align='start',
        ),
        spacing='4',
        width='100%',
        align_items='start',
    )
    return component
