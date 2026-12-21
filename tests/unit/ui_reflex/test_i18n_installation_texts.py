"""Пользовательские тексты MCP и памяти не ссылаются на отсутствующие файлы.

`config/mcp.toml` и `config/memory.toml` в поставке нет: обе подсистемы
настраиваются дефолтами класса и окружением, поэтому путь в подписи вводит
пользователя в заблуждение.
"""

from __future__ import annotations

from src.ui_reflex.i18n import CATALOGS

_DISABLED_KEYS = (
    'workspace.mcp.disabled_note',
    'workspace.mcp.notice_disabled',
    'workspace.memory.notice_disabled',
    'workspace.memory.procedural_disabled',
    'workspace.memory.write_disabled_note',
)


def test_workspace_mcp_and_memory_texts_do_not_reference_missing_config_files() -> None:
    """Ни одна подпись MCP/памяти не упоминает `config/` в обеих локалях."""
    for locale, catalog in CATALOGS.items():
        for key in _DISABLED_KEYS:
            assert key in catalog, f'{locale}: отсутствует ключ {key}'
            assert 'config/' not in catalog[key], f'{locale}: {key} ссылается на файл конфигурации'
        for key, value in catalog.items():
            if key.startswith(('workspace.mcp.', 'workspace.memory.')):
                assert 'config/' not in value, f'{locale}: {key} ссылается на файл конфигурации'
