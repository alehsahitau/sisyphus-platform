"""Контракт реестра документации: ссылки, дубли и покрытие arch.

`docs/README.md` — навигационный вход, а `docs/arch/*.md` описывают пакеты.
Тест ловит битые относительные ссылки, дубли в списках реестра и новый
arch-файл без записи в реестре.
"""

from __future__ import annotations

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_DOCS = _ROOT / 'docs'
_DOCS_README = _DOCS / 'README.md'
_LINK = re.compile(r'!?\[[^\]]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)')
_FENCE = re.compile(r'```.*?```', re.DOTALL)
_SECTION = re.compile(r'^##\s+(.+?)\s*$')
_BULLET_LINK = re.compile(r'^\s*[-*]\s+.*?!?\[[^\]]*\]\(([^)\s]+)')


def _markdown_files() -> list[Path]:
    files = [*sorted(_DOCS.rglob('*.md')), _ROOT / 'README.md', _ROOT / 'AGENTS.md']
    return [path for path in files if path.is_file()]


def _relative_links(path: Path) -> list[str]:
    text = _FENCE.sub('', path.read_text(encoding='utf-8'))
    links: list[str] = []
    for raw in _LINK.findall(text):
        link = raw.strip().strip('<>')
        if not link or link.startswith(('http://', 'https://', 'mailto:', '#')):
            continue
        links.append(link)
    return links


def _link_target(link: str) -> str:
    return link.split('#', 1)[0]


def test_markdown_relative_links_exist() -> None:
    """Все относительные ссылки в документации ведут на существующий путь."""
    broken: list[str] = []
    for path in _markdown_files():
        for link in _relative_links(path):
            target = _link_target(link)
            if not target:
                continue
            resolved = (path.parent / target).resolve()
            if not resolved.exists():
                broken.append(f'{path.relative_to(_ROOT).as_posix()}: {link}')
    assert broken == [], f'битые относительные ссылки: {broken}'


def _registry_sections() -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in _DOCS_README.read_text(encoding='utf-8').splitlines():
        header = _SECTION.match(line)
        if header:
            current = header.group(1).strip()
            continue
        if current is None:
            continue
        match = _BULLET_LINK.match(line)
        if match:
            sections.setdefault(current, []).append(_link_target(match.group(1)))
    return sections


def test_registry_lists_have_no_duplicate_links() -> None:
    """В списках-реестрах `docs/README.md` нет повторяющихся ссылок."""
    duplicates: dict[str, list[str]] = {}
    for section, links in _registry_sections().items():
        seen: set[str] = set()
        repeated: list[str] = []
        for link in links:
            if link in seen:
                repeated.append(link)
            seen.add(link)
        if repeated:
            duplicates[section] = repeated
    assert duplicates == {}, f'дубли ссылок в разделах реестра: {duplicates}'


def test_every_arch_document_is_in_registry() -> None:
    """Каждый файл `docs/arch/*.md` ровно один раз перечислен в разделе `arch`."""
    arch_files = {f'arch/{path.name}' for path in (_DOCS / 'arch').glob('*.md')}
    listed = _registry_sections().get('arch', [])
    assert len(listed) == len(set(listed)), 'дубли в разделе arch'
    assert set(listed) == arch_files, {
        'missing': sorted(arch_files - set(listed)),
        'extra': sorted(set(listed) - arch_files),
    }


def test_every_user_document_is_in_registry() -> None:
    """Каждый файл `docs/user/*.md` (кроме README) есть в карте `user/README.md`."""
    user_readme = (_DOCS / 'user' / 'README.md').read_text(encoding='utf-8')
    missing: list[str] = []
    for path in sorted((_DOCS / 'user').glob('*.md')):
        if path.name == 'README.md':
            continue
        if path.name not in user_readme:
            missing.append(path.name)
    assert missing == [], f'user-файлы без записи в user/README.md: {missing}'
