"""Продуктовые скиллы агентов платформы: библиотека и привязка к спекам.

Пакет содержит данные поставки — md-каталоги скиллов в `library/` — и карту
источников (`catalog.AGENT_SKILL_SOURCES`), по которой composition root
монтирует `/skills/` в VFS агентов через `build_agent_backend()`. Скиллы
продуктовых агентов — не скиллы coding-агентов репозитория (корень `.skills/`).
"""

from __future__ import annotations

from src.agent_core.skills.catalog import AGENT_SKILL_SOURCES, LIBRARY_ROOT, library_dirs
from src.agent_core.skills.packaged_backend import PackagedSkillsBackend, build_agent_backend

__all__ = [
    'AGENT_SKILL_SOURCES',
    'LIBRARY_ROOT',
    'PackagedSkillsBackend',
    'build_agent_backend',
    'library_dirs',
]
