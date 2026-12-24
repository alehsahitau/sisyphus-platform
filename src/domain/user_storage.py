"""Ключи объектного хранилища пользователя.

S3 хранит контент, PostgreSQL — только метаданные и ссылки. Ключи строит
домен, а не S3-адаптер: один формат для входа, памяти, inbox и skills.
"""

from __future__ import annotations

__all__ = [
    'INBOX_SEGMENT',
    'INPUT_SEGMENT',
    'LEGACY_OBJECT_ROOT',
    'MEMORY_SEGMENT',
    'SKILLS_SEGMENT',
    'STAGING_SEGMENT',
    'USER_OBJECT_ROOT',
    'inbox_object_key',
    'legacy_user_object_prefix',
    'memory_object_key',
    'memory_revision_prefix',
    'user_inbox_prefix',
    'user_input_prefix',
    'user_memory_prefix',
    'user_object_prefix',
    'user_skills_prefix',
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
STAGING_SEGMENT = 'staging'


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
