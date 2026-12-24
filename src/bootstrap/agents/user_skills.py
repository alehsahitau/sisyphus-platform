"""Пользовательские скиллы в composition root: сервис, резерв имён и спеки.

Сервис строит integrator из `MemoryContentPort` и `FileMemoryPolicy`; этот
модуль добавляет к нему список зарезервированных имён продуктовой библиотеки
и умеет расширять спеку главного агента (и его саб-агентов) источником
`/skills/user/` и capability `user_skills`. Поддержка и фоновое исследование
этот источник не получают.
"""

from __future__ import annotations

import re
from functools import lru_cache
from importlib.resources import files
from typing import TYPE_CHECKING, Any

import yaml

from src.agent_core.skills.catalog import LIBRARY_ROOT, USER_SKILLS_SOURCE
from src.application.user_skills.service import UserSkillsService
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Collection
    from importlib.resources.abc import Traversable

    from src.agent_core.agents.settings import AgentSpec
    from src.application.memory_workspace.policy import FileMemoryPolicy
    from src.application.memory_workspace.ports import MemoryContentPort

__all__ = [
    'build_user_skills_service',
    'reserved_user_skill_names',
    'with_user_skills',
    'with_user_skills_backend',
]

_FRONTMATTER = re.compile(r'^---\s*\n(?P<front>.*?)\n---(?:\n|$)', re.DOTALL)
_log = get_logger(__name__)


def _iter_skill_files(node: Traversable) -> list[Traversable]:
    """Собрать все файлы `SKILL.md` под деревом библиотеки."""
    found: list[Traversable] = []
    for item in sorted(node.iterdir(), key=lambda entry: entry.name):
        if item.is_dir():
            found.extend(_iter_skill_files(item))
        elif item.name == 'SKILL.md' and item.is_file():
            found.append(item)
    return found


def _skill_name(skill_file: Traversable) -> str | None:
    """Прочитать имя скилла из frontmatter `SKILL.md`."""
    try:
        text = skill_file.read_text(encoding='utf-8')
    except Exception as exc:  # noqa: BLE001 - недоступный ресурс не должен ломать сборку
        _log.warning('библиотека скиллов: SKILL.md не прочитан', extra={'error_type': type(exc).__name__})
        return None
    match = _FRONTMATTER.match(text)
    if match is None:
        return None
    try:
        data: Any = yaml.safe_load(match.group('front'))
    except yaml.YAMLError as exc:
        _log.warning('библиотека скиллов: битый frontmatter', extra={'error_type': type(exc).__name__})
        return None
    if not isinstance(data, dict):
        return None
    name: object = data.get('name')
    if isinstance(name, str):
        stripped = name.strip()
        if stripped:
            return stripped
    return None


@lru_cache(maxsize=1)
def reserved_user_skill_names() -> tuple[str, ...]:
    """Вернуть отсортированные имена продуктовых скиллов из библиотеки пакета."""
    root = files('src.agent_core.skills').joinpath(LIBRARY_ROOT)
    names: set[str] = set()
    for skill_file in _iter_skill_files(root):
        name = _skill_name(skill_file)
        if name is not None:
            names.add(name)
    return tuple(sorted(names))


def build_user_skills_service(content: MemoryContentPort, policy: FileMemoryPolicy) -> UserSkillsService:
    """Собрать сервис пользовательских скиллов с резервом продуктовых имён."""
    reserved: Collection[str] = reserved_user_skill_names()
    return UserSkillsService(content, policy, reserved_names=reserved)


def _append_user_skills_source(skills: tuple[str, ...]) -> tuple[str, ...]:
    """Добавить источник `/skills/user/` в конец списка без дубля."""
    if USER_SKILLS_SOURCE in skills:
        return skills
    return (*skills, USER_SKILLS_SOURCE)


def with_user_skills[Spec: 'AgentSpec'](spec: Spec) -> Spec:
    """Включить пользовательские скиллы спеке и всем её саб-агентам.

    Источник дописывается после продуктовых, чтобы не менять их порядок;
    повторный вызов идемпотентен.
    """
    capabilities = spec.capabilities
    subagents = tuple(with_user_skills(subagent) for subagent in capabilities.subagents)
    skills = _append_user_skills_source(capabilities.skills)
    if capabilities.user_skills and skills == capabilities.skills and subagents == capabilities.subagents:
        return spec
    updated = capabilities.model_copy(
        update={
            'user_skills': True,
            'skills': skills,
            'subagents': subagents,
        }
    )
    return spec.model_copy(update={'capabilities': updated})


def with_user_skills_backend[Spec: 'AgentSpec'](spec: Spec, backend: Any) -> Spec:
    """Прописать per-user backend спеке и саб-агентам с `capabilities.user_skills`.

    Саб-агенты без доступа к пользовательским скиллам сохраняют собственный
    backend: единый backend маршрута `/skills/user/` не расширяет их права.
    """
    capabilities = spec.capabilities
    subagents = tuple(
        with_user_skills_backend(subagent, backend) if subagent.capabilities.user_skills else subagent
        for subagent in capabilities.subagents
    )
    updates: dict[str, Any] = {}
    if capabilities.user_skills:
        updates['backend'] = backend
    if subagents != capabilities.subagents:
        updates['capabilities'] = capabilities.model_copy(update={'subagents': subagents})
    if not updates:
        return spec
    return spec.model_copy(update=updates)
