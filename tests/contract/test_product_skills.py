"""Контракты продуктовых скиллов: формат SKILL.md, layout ↔ источники, инструменты.

Скиллы — данные поставки: контракт фиксирует, что каждый `SKILL.md` в
`src/agent_core/skills/library/` парсится по формату Agent Skills, что
источники спек указывают на существующие каталоги без сирот, что
`metadata.include_tools` — space-separated строка из bundle агента, и что
скилл не обещает инструмент, которого нет у загрузившего его агента.
"""

from __future__ import annotations

import re
from importlib.resources import files
from pathlib import PurePosixPath
from typing import Any

import yaml

from src.agent_core.registry.specs import ASSISTANT_ID, DEFAULT_PRODUCT_SPECS
from src.agent_core.skills import AGENT_SKILL_SOURCES, LIBRARY_ROOT, library_dirs
from src.bootstrap.tools.tool_bundles import BUNDLES, FILE_MEMORY_BUNDLES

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
    _validate_include_tools(source_dir, skill_name, meta, body)
    return meta


def _body(content: str) -> str:
    """Вернуть тело SKILL.md после frontmatter."""
    match = _FRONTMATTER.match(content)
    assert match is not None, 'нет frontmatter'
    return content[match.end() :]


def _validate_include_tools(source_dir: str, skill_name: str, meta: dict[str, Any], body: str) -> None:
    """`metadata.include_tools` — space-separated строка имён, упомянутых в теле."""
    metadata = meta.get('metadata')
    if metadata is None:
        return
    assert isinstance(metadata, dict), f'{source_dir}/{skill_name}: metadata не отображение'
    include = metadata.get('include_tools')
    if include is None:
        return
    assert isinstance(include, str), f'{source_dir}/{skill_name}: include_tools должен быть строкой, не списком'
    tokens = include.split()
    assert tokens, f'{source_dir}/{skill_name}: include_tools пуст'
    assert ',' not in include, f'{source_dir}/{skill_name}: include_tools разделяется пробелами, не запятыми'
    assert len(tokens) == len(set(tokens)), f'{source_dir}/{skill_name}: include_tools содержит дубли'
    for token in tokens:
        mentioned = re.search(rf'(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])', body)
        assert mentioned is not None, f'{source_dir}/{skill_name}: include_tools {token!r} не упомянут в теле'


def _bundle_tools(agent: str) -> set[str]:
    """Инструменты агента в обоих режимах: обычном и файловой памяти."""
    return set(BUNDLES[agent]) | set(FILE_MEMORY_BUNDLES[agent])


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
    """Скилл не обещает инструмент вне bundle загрузившего его агента."""
    subagent_tasks = {
        spec.name: {f'task_{sub.name}' for sub in spec.capabilities.subagents} for spec in DEFAULT_PRODUCT_SPECS
    }
    skills_by_agent: dict[str, list[tuple[str, str, str]]] = {name: [] for name in AGENT_SKILL_SOURCES}
    for source_dir, skill_name, content in _skill_files():
        for agent, sources in AGENT_SKILL_SOURCES.items():
            if any(source == f'/skills/{source_dir}/' for source in sources):
                skills_by_agent[agent].append((source_dir, skill_name, content))
    known = set().union(*(set(names) for names in (*BUNDLES.values(), *FILE_MEMORY_BUNDLES.values())))

    for agent, loaded in skills_by_agent.items():
        assert loaded, f'{agent}: источники не указывают ни на один скилл'
        allowed = _bundle_tools(agent) | _BUILTIN_TOOLS | subagent_tasks[agent]
        for source_dir, skill_name, content in loaded:
            mentioned = {token for token in _BACKTICK_TOKEN.findall(content) if token in known}
            missing = mentioned - allowed
            assert not missing, f'{source_dir}/{skill_name}: недоступны агенту {agent}: {sorted(missing)}'


def test_skill_include_tools_are_bundle_tools_for_loading_agents() -> None:
    """`metadata.include_tools` перечисляет инструменты из bundle каждого агента-потребителя."""
    for source_dir, skill_name, content in _skill_files():
        meta = _parse_skill(source_dir, skill_name, content)
        include = (meta.get('metadata') or {}).get('include_tools')
        assert include, f'{source_dir}/{skill_name}: пустой include_tools'
        tokens = set(str(include).split())
        for agent, sources in AGENT_SKILL_SOURCES.items():
            if not any(source == f'/skills/{source_dir}/' for source in sources):
                continue
            missing = tokens - _bundle_tools(agent)
            assert not missing, f'{source_dir}/{skill_name}: вне bundle агента {agent}: {sorted(missing)}'


def test_skill_include_tools_extend_to_full_working_set() -> None:
    """`include_tools` общего агента покрывает весь рабочий bundle, включая действия."""
    spec = DEFAULT_PRODUCT_SPECS[0]
    assert spec.name == ASSISTANT_ID
    loaded = [item for item in _skill_files() if item[0] == 'assistant']
    assert loaded
    for source_dir, skill_name, content in loaded:
        meta = _parse_skill(source_dir, skill_name, content)
        include = set(str((meta.get('metadata') or {}).get('include_tools')).split())
        assert include == _bundle_tools(spec.name), f'{source_dir}/{skill_name}: неполный include_tools'


def test_skill_body_tool_mentions_are_in_include_tools() -> None:
    """Известный инструмент, упомянутый в теле скилла, входит в `metadata.include_tools`.

    `SkillsMiddleware` раскрывает deferred-инструменты только из `include_tools`:
    упоминание инструмента в теле без записи в наборе оставит вызов скрытым.
    """
    loaded = [item for item in _skill_files() if item[0] == 'assistant']
    assert loaded
    known = set().union(*(set(names) for names in (*BUNDLES.values(), *FILE_MEMORY_BUNDLES.values())))
    for source_dir, skill_name, content in loaded:
        meta = _parse_skill(source_dir, skill_name, content)
        include = set(str((meta.get('metadata') or {}).get('include_tools')).split())
        mentioned = {token for token in _BACKTICK_TOKEN.findall(_body(content)) if token in known}
        missing = mentioned - include
        assert not missing, f'{source_dir}/{skill_name}: упомянуты вне include_tools: {sorted(missing)}'


def test_platform_bundles_and_skills_cover_only_platform_agents() -> None:
    """Платформенные bundles и скиллы заданы только для агентов платформы."""
    assert set(BUNDLES) == {'assistant', 'support_assistant', 'research_assistant'}
    assert FILE_MEMORY_BUNDLES == BUNDLES
    assert set(AGENT_SKILL_SOURCES) == {'assistant'}
    assert set(BUNDLES['assistant']) == {
        'fetch_public_document',
        'search_public_web',
        'search_memory',
        'propose_memory_note',
        'session_search',
    }
    assert set(BUNDLES['support_assistant']) == {'search_product_docs', 'get_run_diagnostics'}
    assert set(BUNDLES['research_assistant']) == {
        'fetch_public_document',
        'search_public_web',
        'session_search',
    }
    assert {source_dir for source_dir, _name, _content in _skill_files()} == {'assistant'}


def test_skill_sources_are_absolute_posix_paths() -> None:
    """Источники — абсолютные POSIX-пути с завершающим слэшем (контракт CompositeBackend)."""
    for sources in AGENT_SKILL_SOURCES.values():
        for source in sources:
            path = PurePosixPath(source)
            assert source.startswith('/'), f'{source}: путь не абсолютный'
            assert source.endswith('/'), f'{source}: нет завершающего слэша'
            assert '..' not in path.parts, f'{source}: относительные сегменты запрещены'
