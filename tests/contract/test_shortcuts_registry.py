"""Контракт горячих клавиш: Python-реестр, JS-карты и таблица справки.

Проверка связывает три места: `workspace/shortcuts.py` (разделы и действия),
`assets/shortcuts.js` (обработчик в браузере) и `docs/user/09-settings.md`
(таблица для пользователя). Расхождение любого из них — ошибка контракта.
"""

from __future__ import annotations

import re
from pathlib import Path

from src.ui_reflex.i18n.catalog import CATALOGS
from src.ui_reflex.workspace.navigation import SHORTCUT_SECTIONS
from src.ui_reflex.workspace.shortcuts import SHORTCUT_ACTIONS, shortcut_rows

_ROOT = Path(__file__).resolve().parents[2]


def _js_maps() -> tuple[dict[str, str], dict[str, str]]:
    """Карты `SECTIONS` и `ACTIONS` из клиентского обработчика."""
    source = (_ROOT / 'assets' / 'shortcuts.js').read_text(encoding='utf-8')
    sections_block = re.search(r'var SECTIONS = \{(.*?)\};', source, re.DOTALL)
    actions_block = re.search(r'var ACTIONS = \{(.*?)\};', source, re.DOTALL)
    assert sections_block is not None
    assert actions_block is not None
    sections = {str(key): str(value) for key, value in re.findall(r"'(\d)':\s*'([a-z_]+)'", sections_block.group(1))}
    actions = {str(key): str(value) for key, value in re.findall(r'(\w+):\s*\'([a-z-]+)\'', actions_block.group(1))}
    return sections, actions


def test_shortcuts_js_matches_python_registry() -> None:
    """JS-карты разделов и действий совпадают с Python-реестром."""
    sections, actions = _js_maps()

    assert sections == dict(SHORTCUT_SECTIONS)
    assert actions == {item.code: item.action for item in SHORTCUT_ACTIONS}


def test_shortcut_labels_exist_in_both_locales() -> None:
    """У каждой строки таблицы есть подпись в RU и EN, а клавиши уникальны."""
    rows = shortcut_rows()
    keys = [key for key, _ in rows]
    assert len(keys) == len(set(keys))
    for _, label_key in rows:
        for locale in ('ru', 'en'):
            assert label_key in CATALOGS[locale], label_key
            assert CATALOGS[locale][label_key].strip()


def test_shortcuts_docs_table_matches_registry() -> None:
    """Таблица справки перечисляет те же кейкапы действий, что и реестр."""
    text = (_ROOT / 'docs' / 'user' / '09-settings.md').read_text(encoding='utf-8')
    table = re.findall(r'^\| `([^`]+)` \|', text, re.MULTILINE)

    assert 'Alt+1…8' in table
    for item in SHORTCUT_ACTIONS:
        assert item.key in table, item.key
