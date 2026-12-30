"""Настройки и справка: фасад секций экрана настроек.

Секции живут в `settings_<раздел>.py`; прежние импортируемые имена сохранены.
"""

from __future__ import annotations

from src.ui_reflex.design.appearance import THEME_OPTIONS
from src.ui_reflex.workspace.components.automations import (
    _automation_form_dialog,
    _automation_row,
    _automations_section,
)
from src.ui_reflex.workspace.components.settings_appearance import (
    _LOCALE_LABEL_KEYS,
    _appearance_section,
    _language_section,
    _locale_option,
)
from src.ui_reflex.workspace.components.settings_common import (
    _SETTINGS_NAV,
    SETTINGS_ANCHOR_AUTOMATIONS,
    _definition,
    _field_label,
    _reveal_key_script,
    _section,
    _settings_nav,
)
from src.ui_reflex.workspace.components.settings_data import (
    _CONFIRM_WORD,
    _danger_row,
    _data_section,
    _delete_account_control,
    _diagnostics_section,
    _retention_summary,
    _shortcut_item,
    _shortcuts_section,
)
from src.ui_reflex.workspace.components.settings_docs import (
    _doc_row,
    _docs_content,
)
from src.ui_reflex.workspace.components.settings_layout import (
    _settings_content,
)
from src.ui_reflex.workspace.components.settings_llm import (
    _llm_provider_card,
    _models_section,
    _provider_form,
    _server_provider_card,
)
from src.ui_reflex.workspace.components.settings_tokens import (
    _cli_token_once_panel,
    _cli_token_row,
    _cli_tokens_section,
)

__all__ = [
    'SETTINGS_ANCHOR_AUTOMATIONS',
    'THEME_OPTIONS',
    '_CONFIRM_WORD',
    '_LOCALE_LABEL_KEYS',
    '_SETTINGS_NAV',
    '_appearance_section',
    '_automation_form_dialog',
    '_automation_row',
    '_automations_section',
    '_cli_token_once_panel',
    '_cli_token_row',
    '_cli_tokens_section',
    '_danger_row',
    '_data_section',
    '_definition',
    '_delete_account_control',
    '_diagnostics_section',
    '_doc_row',
    '_docs_content',
    '_field_label',
    '_language_section',
    '_llm_provider_card',
    '_locale_option',
    '_models_section',
    '_provider_form',
    '_retention_summary',
    '_reveal_key_script',
    '_section',
    '_server_provider_card',
    '_settings_content',
    '_settings_nav',
    '_shortcut_item',
    '_shortcuts_section',
]
