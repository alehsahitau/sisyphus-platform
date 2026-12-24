"""Покрытие пользовательской справки: ссылки README и все разделы реестра.

README — вход в справку, а `SECTION_REGISTRY` — канонический список разделов.
Тест ловит битую ссылку, страницу вне оглавления и новый раздел, для которого
не решено, где о нём рассказано пользователю.
"""

from __future__ import annotations

import re
from pathlib import Path

from src.ui_reflex.workspace.navigation import SECTION_REGISTRY, SECTIONS

_ROOT = Path(__file__).resolve().parents[2]
_DOCS = _ROOT / 'docs' / 'user'
_README = _DOCS / 'README.md'
_LINK = re.compile(r'\[[^\]]+\]\(([^)]+)\)')

#: Где пользователь читает о разделе: отдельная страница либо строка README.
SECTION_DOCS: dict[str, str] = {
    'today': '12-today.md',
    'chat': '02-chat.md',
    'memory': '05-memory.md',
    'mcp': '08-mcp.md',
    'review': '03-approvals.md',
    'goals': '04-goals.md',
    'research': '15-research.md',
    'history': '07-history.md',
    'docs': 'README.md',
    'settings': '09-settings.md',
}


def _readme_links() -> set[str]:
    """Локальные markdown-ссылки из README (без внешних URL)."""
    links = _LINK.findall(_README.read_text(encoding='utf-8'))
    return {link for link in links if not link.startswith(('http://', 'https://', '#'))}


def test_readme_links_every_user_page_and_no_broken_links() -> None:
    """Все страницы справки достижимы из README, а ссылки не ведут в пустоту."""
    links = _readme_links()

    for target in links:
        assert (_DOCS / target).is_file(), target
    pages = {path.name for path in _DOCS.glob('*.md') if path.name != 'README.md'}
    assert pages <= links, sorted(pages - links)


def test_user_docs_cover_every_section_of_registry() -> None:
    """У каждого раздела реестра есть страница или строка README."""
    assert set(SECTION_DOCS) == set(SECTIONS)
    assert {spec.key for spec in SECTION_REGISTRY} == set(SECTIONS)
    links = _readme_links()
    for section, page in SECTION_DOCS.items():
        assert (_DOCS / page).is_file(), f'{section}: {page}'
        if page != 'README.md':
            assert page in links, f'{section}: {page} не связан из README'
    assert _DOCS.joinpath(SECTION_DOCS['research']).read_text(encoding='utf-8').startswith('# Исследования')
