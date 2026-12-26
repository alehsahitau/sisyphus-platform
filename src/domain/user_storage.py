"""Ключи объектного хранилища пользователя.

S3 хранит контент, PostgreSQL — только метаданные и ссылки. Ключи строит
домен, а не S3-адаптер: один формат для входа, памяти, inbox и skills.
"""

from __future__ import annotations

import re

__all__ = [
    'INBOX_SEGMENT',
    'INPUT_SEGMENT',
    'LEGACY_OBJECT_ROOT',
    'MEMORY_SEGMENT',
    'SKILLS_HISTORY_SEGMENT',
    'SKILLS_SEGMENT',
    'SKILLS_STAGING_SEGMENT',
    'SKILL_PROPOSALS_SEGMENT',
    'STAGING_SEGMENT',
    'USER_OBJECT_ROOT',
    'inbox_object_key',
    'legacy_user_object_prefix',
    'memory_object_key',
    'memory_revision_prefix',
    'skill_history_object_key',
    'skill_history_prefix',
    'skill_history_revision_prefix',
    'skill_proposal_object_key',
    'skill_staging_job_prefix',
    'skill_staging_object_key',
    'user_inbox_prefix',
    'user_input_prefix',
    'user_memory_prefix',
    'user_object_prefix',
    'user_skill_proposals_prefix',
    'user_skills_history_prefix',
    'user_skills_prefix',
    'user_skills_staging_prefix',
    'user_staging_job_prefix',
    'user_staging_object_key',
    'user_staging_prefix',
]

USER_OBJECT_ROOT = 'users'
#: Корень legacy-объектов прошлых версий; удаляется best-effort при удалении аккаунта.
LEGACY_OBJECT_ROOT = 'documents'
INPUT_SEGMENT = 'input'
MEMORY_SEGMENT = 'memory'
INBOX_SEGMENT = 'inbox'
SKILLS_SEGMENT = 'skills'
SKILLS_HISTORY_SEGMENT = 'skills_history'
SKILLS_STAGING_SEGMENT = 'skills_staging'
SKILL_PROPOSALS_SEGMENT = 'skill_proposals'
STAGING_SEGMENT = 'staging'

_SAFE_SEGMENT = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$')
_SAFE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
_SKILL_SLUG = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}$')


def _require_segment(value: object, *, name: str, pattern: re.Pattern[str] | None = None) -> str:
    """Проверить сегмент ключа: без слэшей, обхода пути и управляющих символов."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f'{name} должен быть непустым безопасным сегментом')
    checker = pattern or _SAFE_SEGMENT
    if checker.fullmatch(value) is None:
        raise ValueError(f'{name} содержит недопустимые символы')
    return value


def _require_identifier(value: str, *, name: str) -> str:
    """Отклонить пустой идентификатор до сборки ключа."""
    if not value or not value.strip():
        raise ValueError(f'{name} должен быть непустым')
    return value


def user_object_prefix(user_id: str) -> str:
    """Вернуть префикс всех объектов пользователя для удаления аккаунта."""
    return f'{USER_OBJECT_ROOT}/{_require_identifier(user_id, name="user_id")}/'


def legacy_user_object_prefix(user_id: str) -> str:
    """Вернуть legacy-префикс объектов пользователя `documents/{user_id}/`."""
    return f'{LEGACY_OBJECT_ROOT}/{_require_identifier(user_id, name="user_id")}/'


def user_input_prefix(user_id: str) -> str:
    """Префикс входных файлов пользователя `users/{user_id}/input/`."""
    return f'{user_object_prefix(user_id)}{INPUT_SEGMENT}/'


def user_memory_prefix(user_id: str) -> str:
    """Префикс всей Markdown-памяти пользователя."""
    return f'{user_object_prefix(user_id)}{MEMORY_SEGMENT}/'


def memory_revision_prefix(user_id: str, revision: int) -> str:
    """Префикс файлов конкретной ревизии памяти."""
    if revision < 1:
        raise ValueError('revision должен быть положительным')
    return f'{user_memory_prefix(user_id)}rev_{revision}/'


def memory_object_key(user_id: str, revision: int, path: str) -> str:
    """Ключ файла ревизии памяти; `path` уже проверен доменом."""
    return f'{memory_revision_prefix(user_id, revision)}{path}'


def user_inbox_prefix(user_id: str) -> str:
    """Префикс inbox-предложений чат-агента."""
    return f'{user_object_prefix(user_id)}{INBOX_SEGMENT}/'


def inbox_object_key(user_id: str, inbox_id: object) -> str:
    """Ключ Markdown-заметки inbox."""
    return f'{user_inbox_prefix(user_id)}{inbox_id}.md'


def user_skills_prefix(user_id: str) -> str:
    """Префикс пользовательских SKILL.md (не очищается forget_all)."""
    return f'{user_object_prefix(user_id)}{SKILLS_SEGMENT}/'


def user_staging_prefix(user_id: str) -> str:
    """Префикс временных ревизий куратора."""
    return f'{user_object_prefix(user_id)}{STAGING_SEGMENT}/'


def user_staging_job_prefix(user_id: str, job_id: object) -> str:
    """Префикс staging-файлов одной задачи куратора до активации ревизии."""
    identifier = _require_identifier(str(job_id), name='job_id')
    return f'{user_staging_prefix(user_id)}{identifier}/'


def user_staging_object_key(user_id: str, job_id: object, path: str) -> str:
    """Ключ staging-файла куратора; `path` уже проверен доменом."""
    return f'{user_staging_job_prefix(user_id, job_id)}{path}'


def user_skills_history_prefix(user_id: str) -> str:
    """Префикс immutable-снимков ревизий пользовательских скиллов."""
    return f'{user_object_prefix(user_id)}{SKILLS_HISTORY_SEGMENT}/'


def skill_history_prefix(user_id: str, skill_id: str) -> str:
    """Префикс истории одного пользовательского скилла."""
    slug = _require_segment(skill_id, name='skill_id', pattern=_SKILL_SLUG)
    return f'{user_skills_history_prefix(user_id)}{slug}/'


def skill_history_revision_prefix(user_id: str, skill_id: str, revision: str) -> str:
    """Префикс снимка конкретной ревизии скилла (SHA-256 или серверный id)."""
    safe_revision = _require_segment(revision, name='revision')
    return f'{skill_history_prefix(user_id, skill_id)}{safe_revision}/'


def skill_history_object_key(user_id: str, skill_id: str, revision: str) -> str:
    """Ключ immutable-снимка `SKILL.md` для отката и аудита."""
    return f'{skill_history_revision_prefix(user_id, skill_id, revision)}SKILL.md'


def user_skills_staging_prefix(user_id: str) -> str:
    """Префикс временных объектов курации скиллов (очищается после commit/ошибки)."""
    return f'{user_object_prefix(user_id)}{SKILLS_STAGING_SEGMENT}/'


def skill_staging_job_prefix(user_id: str, job_id: object) -> str:
    """Префикс staging-объектов одной задачи курации скиллов."""
    identifier = _require_segment(str(job_id), name='job_id')
    return f'{user_skills_staging_prefix(user_id)}{identifier}/'


def skill_staging_object_key(user_id: str, job_id: object, name: str) -> str:
    """Ключ временного объекта задачи курации скиллов без обхода пути."""
    safe_name = _require_segment(name, name='name', pattern=_SAFE_NAME)
    return f'{skill_staging_job_prefix(user_id, job_id)}{safe_name}'


def user_skill_proposals_prefix(user_id: str) -> str:
    """Префикс JSON-предложений пользовательских скиллов в S3."""
    return f'{user_object_prefix(user_id)}{SKILL_PROPOSALS_SEGMENT}/'


def skill_proposal_object_key(user_id: str, proposal_id: object) -> str:
    """Ключ JSON предложения скилла: `users/<id>/skill_proposals/<uuid>.json`."""
    identifier = _require_segment(str(proposal_id), name='proposal_id')
    return f'{user_skill_proposals_prefix(user_id)}{identifier}.json'
