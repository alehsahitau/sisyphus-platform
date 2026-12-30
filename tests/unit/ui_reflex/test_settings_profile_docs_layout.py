"""Контракт раскладки разделов «Настройки» и «Документация».

Проверяется то, на что опирается пользователь и e2e: локальная навигация по
якорям без нового маршрута, постоянные подписи полей, один primary на форму,
отдельный danger-раздел и двухпанельная справка с активным пунктом.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.workspace.components.settings import (
    _doc_row,
    _docs_content,
    _language_section,
    _llm_provider_card,
    _settings_content,
)
from src.ui_reflex.workspace.components.settings_common import (
    _SETTINGS_NAV,
    SETTINGS_ANCHOR_AUTOMATIONS,
)

if TYPE_CHECKING:
    import reflex as rx

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')

#: Якоря настроек: порядок совпадает с пунктами локальной навигации.
_SETTINGS_ANCHORS: tuple[str, ...] = (
    'settings-appearance',
    'settings-language',
    'settings-models',
    'settings-cli-tokens',
    SETTINGS_ANCHOR_AUTOMATIONS,
    'settings-shortcuts',
    'settings-data',
    'settings-diagnostics',
)

#: Поля формы провайдера: у каждого обязана быть постоянная подпись.
_PROVIDER_FIELDS: tuple[str, ...] = (
    'llm-provider-label',
    'llm-provider-base-url',
    'llm-provider-compatibility',
    'llm-provider-default-model',
    'llm-provider-models',
    'llm-provider-key',
)


def _markup(component: rx.Component) -> str:
    """Плоское дерево компонента: подписи, `Var`-выражения и props.

    Строковые литералы Reflex сериализует с `\\uXXXX`, поэтому эскейпы
    раскрываются: тест сравнивает пользовательский текст, а не его запись.
    """
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            expression = getattr(node, '_js_expr', None)
            chunks.append(str(expression) if expression is not None else str(node))

    walk(component.render())
    return _UNICODE_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), '\n'.join(chunks))


def test_settings_has_local_nav_with_matching_section_anchors() -> None:
    """Каждый пункт локальной навигации ведёт на существующий якорь секции."""
    # Arrange
    component = _settings_content()
    assert tuple(item.anchor for item in _SETTINGS_NAV) == _SETTINGS_ANCHORS

    # Act
    markup = _markup(component)

    # Assert
    for anchor in _SETTINGS_ANCHORS:
        assert f'"data-settings-nav":"{anchor}"' in markup, anchor
        assert f'id:"{anchor}"' in markup, anchor
        assert f'to:"#{anchor}"' in markup, anchor
    assert markup.count('"data-anchor-nav":"true"') == 1


def test_settings_language_is_a_single_row_switch() -> None:
    """Язык — строка с сегментами, а не отдельная большая карточка."""
    # Arrange
    component = _settings_content()

    # Act
    markup = _markup(component)

    # Assert
    assert markup.count('"data-locale-switch":"true"') == 1
    assert '"data-locale-option":"ru"' in markup
    assert '"data-locale-option":"en"' in markup
    assert 'settings.language_description' in markup


def test_provider_form_has_persistent_labels_for_every_field() -> None:
    """У каждого поля формы провайдера есть подпись, связанная через `html_for`."""
    # Arrange
    component = _settings_content()

    # Act
    markup = _markup(component)

    # Assert
    for field_id in _PROVIDER_FIELDS:
        assert f'htmlFor:"{field_id}"' in markup, field_id
        assert f'id:"{field_id}"' in markup, field_id


def test_provider_row_keeps_key_action_local_and_revealable() -> None:
    """Ключ провайдера: password, reveal рядом и кнопки у поля, а не в шапке."""
    # Arrange
    item = {
        'provider_id': 'p1',
        'label': 'Zen',
        'base_url': 'https://example.invalid/v1',
        'compatibility': 'openai_chat',
        'default_model': 'm1',
        'models': 'm1, m2',
        'enabled': '1',
        'requires_api_key': '1',
        'key_present': '1',
        'key_hint': 'sk-...3456',
    }

    # Act
    markup = _markup(_llm_provider_card(item))

    # Assert
    assert 'type:"password"' in markup
    assert '"data-icon-button":"reveal-provider-key"' in markup
    assert '"data-icon-button":"forget-llm-key"' in markup
    assert '"data-icon-button":"delete-llm-provider"' in markup
    assert 'htmlFor:"llm-key-p1"' in markup


def test_shortcuts_are_keycaps_not_a_card_per_row() -> None:
    """Горячие клавиши — сетка нативных кейкапов; карточки на строку нет."""
    # Arrange
    component = _settings_content()

    # Act
    markup = _markup(component)

    # Assert
    assert 'settings.shortcuts_title' in markup
    # `rx.text.kbd` — Radix `Kbd`, который рендерит семантический `<kbd>`;
    # отдельного тега `kbd` в дереве компонента поэтому нет.
    assert markup.count('RadixThemesKbd') >= 8


def test_account_deletion_needs_typed_confirmation() -> None:
    """Удаление аккаунта — только со словом подтверждения, введённым руками."""
    # Arrange
    component = _settings_content()

    # Act
    markup = _markup(component)

    # Assert
    assert 'settings.data_title' in markup
    assert 'name:"confirm"' in markup
    assert 'settings.confirm_placeholder' in markup
    assert '"data-action":"delete-account-confirm"' not in markup


def test_docs_is_two_panel_with_active_item_and_back_link() -> None:
    """Справка: оглавление и текст рядом, выбранный пункт отмечен, есть возврат."""
    # Arrange
    component = _docs_content()

    # Act
    markup = _markup(component)

    # Assert
    assert '"data-doc"' in markup
    assert 'id:"docs-content"' in markup
    assert 'workspace.docs.back_to_toc' in markup
    assert 'aria-current' in markup
    assert 'dashed' not in markup


def test_doc_row_marks_selected_page_for_assistive_tech() -> None:
    """Выбранный документ помечен `aria-current`, а не только цветом."""
    # Arrange
    item = {'group': 'arch', 'label': 'Ядро', 'path': 'arch/core.md'}

    # Act
    markup = _markup(_doc_row(item))

    # Assert
    assert 'aria-current' in markup
    assert '"data-doc":"arch/core.md"' in markup


def test_new_section_keys_exist_in_both_locales() -> None:
    """Новые ключи разделов описаны в RU и EN: пустой перевод не рендерится."""
    # Arrange
    keys = (
        'settings.nav_appearance',
        'settings.nav_language',
        'settings.nav_models',
        'settings.nav_cli_tokens',
        'settings.cli_tokens_title',
        'settings.cli_tokens_copy',
        'settings.cli_tokens_once_title',
        'settings.cli_tokens_revoke_title',
        'settings.cli_tokens_limit',
        'settings.nav_shortcuts',
        'settings.nav_data',
        'settings.nav_diagnostics',
        'settings.data_title',
        'settings.models_key_label',
        'settings.models_key_reveal',
        'workspace.docs.title',
        'workspace.docs.toc',
        'workspace.docs.back_to_toc',
        'workspace.docs.empty_title',
        'settings.eyebrow',
        'workspace.docs.eyebrow',
        'workspace.history.eyebrow',
    )

    # Act
    missing = {key for key in keys for locale in ('ru', 'en') if key not in CATALOGS[locale]}

    # Assert
    assert missing == set()


def _heading_counts(component: rx.Component) -> tuple[int, int]:
    """Сколько `h1` и `h2` в дереве: Radix `Heading` без `as_` дал бы лишний `h1`."""
    markup = _markup(component)
    return markup.count('as:"h1"'), markup.count('as:"h2"')


def test_settings_has_one_page_title_and_eight_section_headings() -> None:
    """Заголовок экрана один, а секции (оформление, язык, модели, токены, автоматизации и т. д.) — второй уровень."""
    # Arrange
    component = _settings_content()

    # Act
    h1_count, h2_count = _heading_counts(component)

    # Assert
    assert (h1_count, h2_count) == (1, 8)


def test_language_section_title_is_a_section_heading() -> None:
    """Язык перестал быть отдельной `<p>` 16 px и идёт по общей сетке секций."""
    # Arrange
    component = _language_section()

    # Act
    h1_count, h2_count = _heading_counts(component)

    # Assert
    assert (h1_count, h2_count) == (0, 1)
    assert 'settings.language_title' in _markup(component)


def test_docs_has_one_page_title_and_open_document_heading() -> None:
    """Справка: страница — `h1`, заголовок открытого документа — `h2`, не второй `h1`."""
    # Arrange
    component = _docs_content()

    # Act
    h1_count, h2_count = _heading_counts(component)

    # Assert
    assert (h1_count, h2_count) == (1, 1)


def test_docs_puts_page_before_contents_on_mobile() -> None:
    """На узком экране текст идёт первым, оглавление — после, но остаётся в DOM."""
    # Arrange
    component = _docs_content()

    # Act
    markup = _markup(component)

    # Assert
    assert markup.index('data-doc-path') < markup.index('workspace.docs.toc')
    assert '["order"] : "1"' in markup
    assert '["order"] : "2"' in markup


def test_settings_appearance_marks_active_theme_and_palette() -> None:
    """В настройках тема — нейтральные сегменты, активная тема и схема отмечены."""
    # Arrange
    component = _settings_content()

    # Act
    markup = _markup(component)

    # Assert
    assert markup.count('data-theme-option') == 3
    assert '"data-theme-switch":"true"' in markup
    for key in ('nav.theme_light', 'nav.theme_dark', 'nav.theme_system'):
        assert f'"{key}"' in markup, key
    # Сегменты сами отправляют выбор в браузер: у одиночного segmented_control
    # on_change типизирован как `str | list[str]`, а `set_color_mode` ждёт Literal.
    assert 'setColorMode(_value)' not in markup
    for mode in ('light', 'dark', 'system'):
        assert f'setColorMode("{mode}")' in markup
    assert 'variant:"surface"' in markup
    assert 'aria-pressed' in markup
    assert 'data-active' in markup
    assert 'data-palette-current' in markup
