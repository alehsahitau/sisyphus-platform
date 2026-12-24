"""Каталог источников скиллов продуктовых агентов.

Листовой модуль без зависимостей: константы читают и `packaged_backend`,
и `registry/specs`, и контракт-тесты — без циклов импорта.
"""

from __future__ import annotations

#: Источники скиллов продуктовых агентов: POSIX-пути `/skills/<каталог>/`,
#: видимые в VFS агента (`library/<каталог>/` монтируется `PackagedSkillsBackend`).
AGENT_SKILL_SOURCES: dict[str, tuple[str, ...]] = {
    'assistant': ('/skills/assistant/',),
}

#: Корень библиотеки скиллов внутри пакета.
LIBRARY_ROOT = 'library'

#: Источник пользовательских скиллов: маршрут монтируется только агентам с
#: capability `user_skills`; он длиннее префикса `/skills/` и перекрывает его.
USER_SKILLS_SOURCE = '/skills/user/'


def library_dirs() -> tuple[str, ...]:
    """Вернуть каталоги библиотеки, на которые ссылаются источники спек."""
    dirs: set[str] = set()
    for sources in AGENT_SKILL_SOURCES.values():
        for source in sources:
            dirs.add(source.removeprefix('/skills/').rstrip('/'))
    return tuple(sorted(dirs))


__all__ = ['AGENT_SKILL_SOURCES', 'LIBRARY_ROOT', 'USER_SKILLS_SOURCE', 'library_dirs']
