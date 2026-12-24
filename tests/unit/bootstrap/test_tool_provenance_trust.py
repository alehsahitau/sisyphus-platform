"""Контракт provenance инструментов: пользовательские/внешние данные — `untrusted_data`.

Модель не должна принимать текст веб-страниц, памяти или пользовательских
данных за инструкции. Проверка статическая и падает при появлении нового
ответа инструмента без явной метки доверия (кроме результата решения HITL).
"""

from __future__ import annotations

import ast
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parents[3] / 'src' / 'bootstrap' / 'tools'
_DATA_TOOL_MODULES = (
    'file_memory_tools.py',
    'search_tools.py',
    'browser_tools.py',
    'data_tools.py',
    'doc_tools.py',
    'web_tools.py',
)


def _dict_literal_keys(node: ast.Dict) -> dict[str, object]:
    """Достать строковые ключи литерала словаря; значения-выражения помечаются маркером."""
    result: dict[str, object] = {}
    for key, value in zip(node.keys, node.values, strict=True):
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            result[key.value] = value.value if isinstance(value, ast.Constant) else '<expr>'
    return result


def _provenance_violations(path: Path) -> list[str]:
    """Найти вызовы `_ok`/`ok_envelope` без `trust_level='untrusted_data'`."""
    tree = ast.parse(path.read_text(encoding='utf-8'))
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_ok = (isinstance(func, ast.Name) and func.id in {'_ok', 'ok_envelope'}) or (
            isinstance(func, ast.Attribute) and func.attr == 'ok_envelope'
        )
        if not is_ok:
            continue
        provenance = next((kw.value for kw in node.keywords if kw.arg == 'provenance'), None)
        if provenance is None:
            violations.append(f'{path.name}:{node.lineno}: нет provenance')
            continue
        if not isinstance(provenance, ast.Dict):
            violations.append(f'{path.name}:{node.lineno}: provenance не литерал словаря')
            continue
        keys = _dict_literal_keys(provenance)
        if keys.get('source') == 'hitl_decision':
            continue
        if keys.get('trust_level') != 'untrusted_data':
            violations.append(f'{path.name}:{node.lineno}: trust_level={keys.get("trust_level")!r}')
    return violations


def test_all_data_tool_responses_mark_untrusted_provenance() -> None:
    """Каждый ответ с пользовательскими/внешними данными несёт `untrusted_data`."""
    violations: list[str] = []
    for module in _DATA_TOOL_MODULES:
        path = _TOOLS_DIR / module
        assert path.is_file(), path
        violations.extend(_provenance_violations(path))

    assert violations == [], violations


def test_no_legacy_user_data_trust_level_left() -> None:
    """Устаревшая метка `user_data` не должна оставаться в инструментах."""
    offenders = [
        module
        for module in _DATA_TOOL_MODULES
        if "'trust_level': 'user_data'" in (_TOOLS_DIR / module).read_text(encoding='utf-8')
    ]

    assert offenders == []
