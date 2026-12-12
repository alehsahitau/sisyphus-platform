"""Контракты продуктовых скиллов: формат SKILL.md, layout ↔ источники, инструменты.

Скиллы — данные поставки: контракт фиксирует, что каждый `SKILL.md` в
`src/agent_core/skills/library/` парсится по формату Agent Skills, что
источники спек указывают на существующие каталоги без сирот, и что скилл
не обещает инструмент, которого нет в bundle агента, который его загружает.
"""

from __future__ import annotations

import re
from importlib.resources import files
from pathlib import PurePosixPath
from typing import Any

import yaml

from src.agent_core.registry.specs import DEFAULT_PRODUCT_SPECS
from src.agent_core.skills import AGENT_SKILL_SOURCES, LIBRARY_ROOT, library_dirs
from src.bootstrap.tools.tool_bundles import BUNDLES

_NAME_PATTERN = re.compile(r'^[a-z0-9]+(-[a-z0-9]+)*$')
_FRONTMATTER = re.compile(r'^---\s*\n(.*?)\n---\s*\n', re.DOTALL)
_BACKTICK_TOKEN = re.compile(r'`([a-zA-Z_][a-zA-Z0-9_.]*)')
_MAX_DESCRIPTION = 1024
#: Инструменты deepagents, доступные агентам вне продуктовых bundle'ов.
_BUILTIN_TOOLS = frozenset({'write_todos'})


def _skill_files() -> list[tuple[str, str, str]]:
    """Собрать (каталог-источника, имя-скилла, содержимое SKILL.md) из библиотеки."""
    root = files('src.agent_core.skills').joinpath(LIBRARY_ROOT)
    found: list[tuple[str, str, str]] = []
    for source_dir in library_dirs():
        agent_dir = root.joinpath(source_dir)
        for entry in agent_dir.iterdir():
            if not entry.is_dir():
                continue
            content = entry.joinpath('SKILL.md').read_text(encoding='utf-8')
            found.append((source_dir, entry.name, content))
    return found


def _parse_skill(source_dir: str, skill_name: str, content: str) -> dict[str, Any]:
    match = _FRONTMATTER.match(content)
    assert match is not None, f'{source_dir}/{skill_name}: нет frontmatter'
    meta = yaml.safe_load(match.group(1))
    assert isinstance(meta, dict), f'{source_dir}/{skill_name}: frontmatter не отображение'
    assert meta.get('name') == skill_name, f'{source_dir}/{skill_name}: name != каталогу'
    assert _NAME_PATTERN.match(str(meta['name'])), f'{source_dir}/{skill_name}: имя не по формату'
    description = str(meta.get('description', ''))
    assert description.strip(), f'{source_dir}/{skill_name}: description пуст'
    assert len(description) <= _MAX_DESCRIPTION, f'{source_dir}/{skill_name}: description > 1024'
    body = content[match.end() :]
    assert body.strip(), f'{source_dir}/{skill_name}: тело пустое'
    assert '\r' not in body, f'{source_dir}/{skill_name}: CRLF в теле'
    return meta


def test_every_skill_md_follows_agent_skills_format() -> None:
    """Каждый SKILL.md библиотеки валиден: frontmatter, name==каталог, тело без CRLF."""
    skills = _skill_files()
    assert skills, 'библиотека скиллов пуста'

    for source_dir, skill_name, content in skills:
        _parse_skill(source_dir, skill_name, content)


def test_library_layout_matches_declared_sources() -> None:
    """Источники спек указывают на существующие каталоги; сирот в библиотеке нет."""
    root = files('src.agent_core.skills').joinpath(LIBRARY_ROOT)
    declared = set(library_dirs())
    actual = {entry.name for entry in root.iterdir() if entry.is_dir()}

    assert actual == declared, f'расхождение layout/источников: {actual ^ declared}'
    assert set(AGENT_SKILL_SOURCES) == {spec.name for spec in DEFAULT_PRODUCT_SPECS}


def test_skill_mentions_only_tools_available_to_loading_agents() -> None:
    """Скилл не обещает инструмент вне bundle загрузившего его агента.

    Модель читает тело по требованию: упоминание недоступного инструмента
    провоцирует вызов, который закончится ошибкой политики.
    """
    subagent_tasks = {
        spec.name: {f'task_{sub.name}' for sub in spec.capabilities.subagents} for spec in DEFAULT_PRODUCT_SPECS
    }
    skills_by_agent: dict[str, list[tuple[str, str, str]]] = {name: [] for name in AGENT_SKILL_SOURCES}
    for source_dir, skill_name, content in _skill_files():
        for agent, sources in AGENT_SKILL_SOURCES.items():
            if any(source == f'/skills/{source_dir}/' for source in sources):
                skills_by_agent[agent].append((source_dir, skill_name, content))

    for agent, loaded in skills_by_agent.items():
        assert loaded, f'{agent}: источники не указывают ни на один скилл'
        allowed = set(BUNDLES[agent]) | _BUILTIN_TOOLS | subagent_tasks[agent]
        for source_dir, skill_name, content in loaded:
            mentioned = {token for token in _BACKTICK_TOKEN.findall(content) if token in set().union(*BUNDLES.values())}
            missing = mentioned - allowed
            assert not missing, f'{source_dir}/{skill_name}: недоступны агенту {agent}: {sorted(missing)}'


def test_skill_sources_are_absolute_posix_paths() -> None:
    """Источники — абсолютные POSIX-пути с завершающим слэшем (контракт CompositeBackend)."""
    for sources in AGENT_SKILL_SOURCES.values():
        for source in sources:
            path = PurePosixPath(source)
            assert source.startswith('/'), f'{source}: путь не абсолютный'
            assert source.endswith('/'), f'{source}: нет завершающего слэша'
            assert '..' not in path.parts, f'{source}: относительные сегменты запрещены'
