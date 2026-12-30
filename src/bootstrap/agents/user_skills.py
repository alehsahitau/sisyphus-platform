"""Пользовательские скиллы в composition root: сервис, резерв имён и спеки.

Сервис строит integrator из `MemoryContentPort` и `FileMemoryPolicy`; этот
модуль добавляет к нему список зарезервированных имён продуктовой библиотеки
и умеет расширять спеку главного агента (его ревьюеров и async-воркеров)
источником `/skills/user/` и capability `user_skills`. Поддержка и фоновое
исследование этот источник не получают.
"""

from __future__ import annotations

import re
from functools import lru_cache
from importlib.resources import files
from typing import TYPE_CHECKING, Any

import yaml
from deepagents.backends import StateBackend
from deepagents.backends.composite import CompositeBackend

from src.agent_core.agents.settings import AsyncSubAgentSpec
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
    """Включить пользовательские скиллы спеке, её ревьюерам и async-воркерам.

    Источник дописывается после продуктовых, чтобы не менять их порядок;
    повторный вызов идемпотентен. Async-воркеры получают источник через копию
    в `async_subagents`: их граф строится отдельно.
    """
    capabilities = spec.capabilities
    async_subagents = tuple(with_user_skills(worker) for worker in capabilities.async_subagents)
    reviewers = tuple(with_user_skills(reviewer) for reviewer in capabilities.pre_action_reviewers)
    skills = _append_user_skills_source(capabilities.skills)
    if (
        capabilities.user_skills
        and skills == capabilities.skills
        and async_subagents == capabilities.async_subagents
        and reviewers == capabilities.pre_action_reviewers
    ):
        return spec
    updated = capabilities.model_copy(
        update={
            'user_skills': True,
            'skills': skills,
            'async_subagents': async_subagents,
            'pre_action_reviewers': reviewers,
        }
    )
    return spec.model_copy(update={'capabilities': updated})


def _user_skills_route(backend: Any) -> Any | None:
    """Достать маршрут `/skills/user/` из per-user composite backend.

    Префиксная маршрутизация есть только у `CompositeBackend`; для любого
    другого backend (включая test doubles) маршрут недоступен — fail-closed.
    """
    if not isinstance(backend, CompositeBackend):
        return None
    return backend.routes.get(USER_SKILLS_SOURCE)


def _overlay_user_skills_route(backend: Any, route: Any | None) -> Any:
    """Наложить маршрут `/skills/user/` на собственный backend саб-агента.

    Для `CompositeBackend` сохраняет `default`, `artifacts_root` и все
    существующие routes, подменяя/добавляя только `/skills/user/`. Для
    `backend=None` при наличии маршрута собирает минимальный безопасный
    composite (StateBackend + только `/skills/user/`) без `/memory/`, `/input/`
    и полного per-user backend. Не-composite non-None backend остаётся без
    изменений — fail-closed.
    """
    if backend is None:
        if route is None:
            return None
        return CompositeBackend(default=StateBackend(), routes={USER_SKILLS_SOURCE: route})
    if not isinstance(backend, CompositeBackend):
        return backend
    if route is None or backend.routes.get(USER_SKILLS_SOURCE) is route:
        return backend
    routes = {**backend.routes, USER_SKILLS_SOURCE: route}
    return CompositeBackend(
        default=backend.default,
        routes=routes,
        artifacts_root=backend.artifacts_root,
    )


def _worker_user_skills_backend(backend: Any, route: Any | None) -> Any:
    """Выдать async-воркеру только `/skills/user/` поверх его workspace backend.

    Воркер не получает `/memory/` и `/input/` корневого per-user backend: он
    сохраняет собственный workspace/artifacts и библиотечные маршруты, как
    синхронный саб-агент. Не-composite backend остаётся fail-closed.
    """
    if backend is None:
        if route is None:
            return None
        return CompositeBackend(default=StateBackend(), routes={USER_SKILLS_SOURCE: route})
    if not isinstance(backend, CompositeBackend):
        return backend
    allowed_routes = {'/skills/', '/product-memory/', USER_SKILLS_SOURCE}
    routes = {key: value for key, value in backend.routes.items() if key in allowed_routes}
    if route is not None:
        routes[USER_SKILLS_SOURCE] = route
    if routes == backend.routes:
        return backend
    return CompositeBackend(
        default=backend.default,
        routes=routes,
        artifacts_root=backend.artifacts_root,
    )


def _apply_subagent_user_skills_backend[Spec: 'AgentSpec'](spec: Spec, route: Any | None) -> Spec:
    """Применить overlay `/skills/user/` к ревьюеру или воркеру с capability."""
    capabilities = spec.capabilities
    async_subagents = tuple(
        _apply_subagent_user_skills_backend(worker, route) if worker.capabilities.user_skills else worker
        for worker in capabilities.async_subagents
    )
    reviewers = tuple(
        _apply_subagent_user_skills_backend(reviewer, route) if reviewer.capabilities.user_skills else reviewer
        for reviewer in capabilities.pre_action_reviewers
    )
    updates: dict[str, Any] = {}
    if capabilities.user_skills:
        overlay = _overlay_user_skills_route(spec.backend, route)
        if overlay is not spec.backend:
            updates['backend'] = overlay
    if async_subagents != capabilities.async_subagents or reviewers != capabilities.pre_action_reviewers:
        updates['capabilities'] = capabilities.model_copy(
            update={
                'async_subagents': async_subagents,
                'pre_action_reviewers': reviewers,
            }
        )
    if not updates:
        return spec
    return spec.model_copy(update=updates)


def with_user_skills_backend[Spec: 'AgentSpec'](spec: Spec, backend: Any) -> Spec:
    """Выдать корневой спеке путь `/skills/user/`, а ревьюерам/воркерам — только overlay.

    Корневая спека с `capabilities.user_skills` получает переданный per-user
    backend целиком. Ревьюеры и async-воркеры с capability сохраняют собственный
    backend (`default`, `/skills/`, `/product-memory/`) и получают только
    маршрут `/skills/user/` из переданного composite backend; при
    `backend=None` строится минимальный безопасный composite (StateBackend +
    `/skills/user/`) без `/memory/` и `/input/`. Не-composite non-None backend
    (StateBackend, test doubles) им не передаётся — fail-closed. Спеки без
    capability не меняются.
    """
    route = _user_skills_route(backend)
    capabilities = spec.capabilities
    async_subagents = tuple(
        _apply_subagent_user_skills_backend(worker, route) if worker.capabilities.user_skills else worker
        for worker in capabilities.async_subagents
    )
    reviewers = tuple(
        _apply_subagent_user_skills_backend(reviewer, route) if reviewer.capabilities.user_skills else reviewer
        for reviewer in capabilities.pre_action_reviewers
    )
    updates: dict[str, Any] = {}
    if capabilities.user_skills:
        if isinstance(spec, AsyncSubAgentSpec):
            updates['backend'] = _worker_user_skills_backend(backend, route)
        else:
            updates['backend'] = backend
    if async_subagents != capabilities.async_subagents or reviewers != capabilities.pre_action_reviewers:
        updates['capabilities'] = capabilities.model_copy(
            update={
                'async_subagents': async_subagents,
                'pre_action_reviewers': reviewers,
            }
        )
    if not updates:
        return spec
    return spec.model_copy(update=updates)
