"""Единство переключателей темы и локалей: один список на все экраны."""

from __future__ import annotations

from pathlib import Path

from src.ui_reflex.design.appearance import THEME_OPTIONS
from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.i18n.catalog import LOCALE_LABEL_KEYS, LOCALES
from src.ui_reflex.workspace.components import settings_appearance

_ROOT = Path(__file__).resolve().parents[3]
_COMPONENTS = _ROOT / 'src' / 'ui_reflex'


def test_theme_options_are_single_source() -> None:
    """Тема: три режима и ключи каталога заданы один раз в `design.appearance`."""
    assert tuple(mode for mode, _ in THEME_OPTIONS) == ('light', 'dark', 'system')
    for _mode, label_key in THEME_OPTIONS:
        for locale in ('ru', 'en'):
            assert label_key in CATALOGS[locale], label_key

    sources = {
        name: (_COMPONENTS / 'workspace' / 'components' / name).read_text(encoding='utf-8')
        for name in ('settings_appearance.py', 'shell_chrome.py')
    }
    for name, source in sources.items():
        assert 'THEME_OPTIONS' in source, name
        assert "'nav.theme_light'" not in source, name
        assert "'nav.theme_dark'" not in source, name
        assert "'nav.theme_system'" not in source, name
    appearance = (_COMPONENTS / 'design' / 'appearance.py').read_text(encoding='utf-8')
    assert appearance.count("'nav.theme_light'") == 1


def test_locale_labels_cover_registry_locales() -> None:
    """Подписи языков — один словарь на `LOCALES`, без локального дубля."""
    assert set(LOCALE_LABEL_KEYS) == set(LOCALES)
    for code, label_key in LOCALE_LABEL_KEYS.items():
        assert label_key in CATALOGS[code]
        assert CATALOGS[code][label_key].strip()
    assert settings_appearance._LOCALE_LABEL_KEYS is LOCALE_LABEL_KEYS
    source = (_COMPONENTS / 'workspace' / 'components' / 'settings_appearance.py').read_text(encoding='utf-8')
    assert "'settings.language_ru'" not in source
    assert "'settings.language_en'" not in source


def test_locale_literals_live_only_in_registry() -> None:
    """Сравнения с английской локалью идут через `LOCALES`, а не строковый литерал."""
    files = (
        'i18n/dates.py',
        'i18n/plural.py',
        'i18n/state.py',
        'components/time.py',
        'projection/chat_format.py',
        'workspace/sections/errors.py',
    )
    for relative in files:
        source = (_COMPONENTS / relative).read_text(encoding='utf-8')
        assert "== 'en'" not in source, relative
        assert "!= 'en'" not in source, relative
        assert "_EN = 'en'" not in source, relative
        assert "_EN_LOCALE = 'en'" not in source, relative
        assert "_BASE = 'ru'" not in source, relative
        assert "_SERVER_MESSAGE_LOCALE = 'ru'" not in source, relative
