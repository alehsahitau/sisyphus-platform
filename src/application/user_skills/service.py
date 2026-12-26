"""Сервис пользовательских скиллов: CRUD в S3, серверная сборка и ревизии.

Хранилище — объекты `users/<user_id>/skills/<slug>/SKILL.md` в S3; метаданных
и дат в PostgreSQL нет. Ревизия — SHA-256 точного текста `SKILL.md`. S3 не даёт
атомарного CAS: `expected_revision` проверяется перед записью, поэтому
одновременные правки одного скилла из разных процессов не сериализуются.
"""

from __future__ import annotations

import hashlib
import logging
import unicodedata
from collections.abc import Collection
from typing import TYPE_CHECKING

from src.application.errors import (
    InvalidCommandError,
    NotFoundError,
    SourceUnavailableError,
    VersionConflictError,
)
from src.application.user_skills.dto import UserSkillFields, UserSkillView
from src.application.user_skills.render import (
    MAX_SKILL_SLUG_CHARS,
    compose_skill_description,
    is_valid_user_skill_slug,
    normalize_user_skill_fields,
    parse_skill_markdown,
    render_skill_markdown,
    slugify_user_skill_name,
    validate_user_skill_slug,
)
from src.domain.security import Verdict, scan_text
from src.domain.user_storage import user_skills_prefix

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.memory_workspace.policy import FileMemoryPolicy
    from src.application.memory_workspace.ports import MemoryContentPort

__all__ = [
    'DEFAULT_MAX_SKILLS_PER_USER',
    'UserSkillsService',
    'user_skill_object_key',
    'user_skill_prefix',
]

DEFAULT_MAX_SKILLS_PER_USER = 50
_DISABLED_MESSAGE = 'Пользовательские скиллы выключены.'
_INVALID_SKILL_FILE = 'Файл скилла повреждён или не соответствует формату.'
_SKILL_KEY_PARTS = 2
_log = logging.getLogger(__name__)


def _require_safe_user_id(user_id: str) -> str:
    """Проверить, что user_id — безопасный сегмент ключа без обхода пути."""
    if not isinstance(user_id, str) or not user_id or user_id != user_id.strip():
        raise InvalidCommandError('Некорректный идентификатор пользователя.')
    if any(ch in user_id for ch in ('/', '\\', '\x00')) or user_id in ('.', '..'):
        raise InvalidCommandError('Некорректный идентификатор пользователя.')
    if any(unicodedata.category(ch).startswith('C') for ch in user_id):
        raise InvalidCommandError('Некорректный идентификатор пользователя.')
    return user_id


def user_skill_prefix(user_id: str, skill_id: str) -> str:
    """Вернуть безопасный префикс объектов скилла `users/<uid>/skills/<slug>/`."""
    safe_user = _require_safe_user_id(user_id)
    slug = validate_user_skill_slug(skill_id)
    return f'{user_skills_prefix(safe_user)}{slug}/'


def user_skill_object_key(user_id: str, skill_id: str) -> str:
    """Вернуть ключ `SKILL.md` пользовательского скилла."""
    return f'{user_skill_prefix(user_id, skill_id)}SKILL.md'


def _revision(raw: str) -> str:
    """Вернуть SHA-256 точного текста `SKILL.md`."""
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _slug_from_key(key: str, prefix: str) -> str | None:
    """Извлечь slug из ключа `.../<slug>/SKILL.md`; прочие объекты игнорируются."""
    if not key.startswith(prefix):
        return None
    relative = key[len(prefix) :]
    parts = relative.split('/')
    if len(parts) != _SKILL_KEY_PARTS or parts[1] != 'SKILL.md':
        return None
    slug = parts[0]
    return slug if is_valid_user_skill_slug(slug) else None


def _reject_skill_injection(markdown: str, *, user_id: str, skill_id: str) -> None:
    """Отклонить собираемый `SKILL.md` с инъекцией до записи, не логируя текст."""
    result = scan_text(markdown)
    if result.verdict is Verdict.ALLOW:
        return
    context = {
        'user_id': user_id,
        'skill_id': skill_id,
        'rule_ids': list(result.rule_ids),
        'score': result.score,
        'error_type': 'InvalidCommandError',
    }
    if result.verdict is Verdict.BLOCK:
        _log.error(
            'текст скилла отклонён: инъекция',
            extra={'event': 'memory_injection_blocked', **context},
        )
        raise InvalidCommandError('Текст скилла отклонён: обнаружено подозрительное содержимое.')
    _log.warning(
        'текст скилла помечен как подозрительный',
        extra={'event': 'injection_quarantined', **context},
    )
    raise InvalidCommandError('Текст скилла отклонён: содержимое требует проверки.')


class UserSkillsService:
    """Пользовательские Agent Skills поверх S3-контента и политики памяти."""

    def __init__(
        self,
        content: MemoryContentPort,
        policy: FileMemoryPolicy,
        *,
        reserved_names: Collection[str] | Callable[[], Collection[str]] = (),
        max_skills_per_user: int = DEFAULT_MAX_SKILLS_PER_USER,
    ) -> None:
        """Собрать сервис на порту контента, политике и списке системных имён."""
        if max_skills_per_user < 1:
            raise ValueError('max_skills_per_user должен быть положительным')
        self._content = content
        self._policy = policy
        self._reserved_names = reserved_names
        self._max_skills_per_user = max_skills_per_user

    @property
    def user_skills_active(self) -> bool:
        """Признак активности пользовательских скиллов политикой (для UI)."""
        return self._policy.user_skills_active

    async def list_skills(self, user_id: str) -> list[UserSkillView]:
        """Вернуть скиллы владельца, пропуская повреждённые объекты с WARNING.

        При выключенных пользовательских скиллах возвращает пустой список без
        обращения к хранилищу.
        """
        if not self._policy.user_skills_active:
            return []
        safe_user = _require_safe_user_id(user_id)
        prefix = user_skills_prefix(safe_user)
        keys = await self._list_keys(safe_user)
        views: list[UserSkillView] = []
        seen: set[str] = set()
        for key in sorted(keys):
            slug = _slug_from_key(key, prefix)
            if slug is None or slug in seen:
                continue
            seen.add(slug)
            try:
                raw = await self._content.read_content(key)
            except Exception as exc:  # noqa: BLE001 - недоступный объект не роняет весь список
                _log.warning(
                    'не удалось прочитать пользовательский скилл',
                    extra={'user_id': safe_user, 'skill_id': slug, 'error_type': type(exc).__name__},
                )
                continue
            if raw is None:
                _log.warning(
                    'объект пользовательского скилла отсутствует',
                    extra={'user_id': safe_user, 'skill_id': slug, 'error_type': 'MissingObject'},
                )
                continue
            try:
                fields, description = parse_skill_markdown(slug, raw)
            except Exception as exc:  # noqa: BLE001 - повреждённый файл пропускается, список остаётся живым
                _log.warning(
                    'повреждённый пользовательский скилл пропущен',
                    extra={'user_id': safe_user, 'skill_id': slug, 'error_type': type(exc).__name__},
                )
                continue
            views.append(UserSkillView(skill_id=slug, revision=_revision(raw), fields=fields, description=description))
        views.sort(key=lambda view: (view.title.casefold(), view.skill_id))
        return views

    async def get_skill(self, user_id: str, skill_id: str) -> UserSkillView:
        """Вернуть скилл владельца; чужой, отсутствующий или невалидный slug — NotFound."""
        self._require_active()
        safe_user = _require_safe_user_id(user_id)
        if not is_valid_user_skill_slug(skill_id):
            raise NotFoundError('Скилл не найден.')
        key = user_skill_object_key(safe_user, skill_id)
        raw = await self._read_object(safe_user, skill_id, key)
        if raw is None:
            raise NotFoundError('Скилл не найден.')
        try:
            fields, description = parse_skill_markdown(skill_id, raw)
        except Exception as exc:  # noqa: BLE001 - повреждённый файл типизируется без раскрытия содержимого
            _log.warning(
                'файл пользовательского скилла повреждён',
                extra={'user_id': safe_user, 'skill_id': skill_id, 'error_type': type(exc).__name__},
            )
            raise InvalidCommandError(_INVALID_SKILL_FILE) from None
        return UserSkillView(skill_id=skill_id, revision=_revision(raw), fields=fields, description=description)

    async def save_skill(
        self,
        user_id: str,
        *,
        skill_id: str | None = None,
        fields: UserSkillFields,
        expected_revision: str | None = None,
    ) -> UserSkillView:
        """Создать скилл (без `skill_id`) или обновить существующий slug.

        При создании slug строится из названия: при совпадении с чужим
        пользовательским slug добавляется детерминированный суффикс `-2`,
        `-3`, ...; совпадение с `reserved_names` (продуктовыми скиллами)
        отклоняется. `expected_revision` при создании игнорируется. При
        обновлении slug не меняется, объект обязан существовать, а переданная
        ревизия должна совпасть с SHA-256 текущего файла до записи.
        """
        self._require_active()
        safe_user = _require_safe_user_id(user_id)
        normalized = normalize_user_skill_fields(fields)
        description = compose_skill_description(normalized)
        if expected_revision is not None and not isinstance(expected_revision, str):
            raise InvalidCommandError('Ожидаемая ревизия скилла должна быть строкой.')
        if skill_id is None:
            slug = await self._allocate_slug(safe_user, normalized.name)
            return await self._write_skill(safe_user, slug, normalized, description, created=True)
        validate_user_skill_slug(skill_id)
        key = user_skill_object_key(safe_user, skill_id)
        raw = await self._read_object(safe_user, skill_id, key)
        if raw is None:
            raise NotFoundError('Скилл не найден.')
        if expected_revision is not None and expected_revision != _revision(raw):
            raise VersionConflictError('Скилл был изменён. Обновите форму и попробуйте снова.')
        return await self._write_skill(safe_user, skill_id, normalized, description, created=False)

    async def delete_skill(
        self,
        user_id: str,
        skill_id: str,
        *,
        expected_revision: str | None = None,
    ) -> None:
        """Удалить скилл владельца и весь его префикс; ревизия проверяется до удаления."""
        self._require_active()
        safe_user = _require_safe_user_id(user_id)
        if not is_valid_user_skill_slug(skill_id):
            raise NotFoundError('Скилл не найден.')
        if expected_revision is not None and not isinstance(expected_revision, str):
            raise InvalidCommandError('Ожидаемая ревизия скилла должна быть строкой.')
        prefix = user_skill_prefix(safe_user, skill_id)
        key = f'{prefix}SKILL.md'
        raw = await self._read_object(safe_user, skill_id, key)
        if raw is None:
            raise NotFoundError('Скилл не найден.')
        if expected_revision is not None and expected_revision != _revision(raw):
            raise VersionConflictError('Скилл был изменён. Обновите форму и попробуйте снова.')
        try:
            deleted = await self._content.delete_prefix(prefix)
        except Exception as exc:
            _log.error(
                'не удалось удалить пользовательский скилл',
                extra={'user_id': safe_user, 'skill_id': skill_id, 'error_type': type(exc).__name__},
            )
            raise SourceUnavailableError('Хранилище скиллов недоступно.') from exc
        if deleted == 0:
            _log.warning(
                'объект пользовательского скилла исчез до удаления',
                extra={'user_id': safe_user, 'skill_id': skill_id, 'error_type': 'MissingObject'},
            )
            raise NotFoundError('Скилл не найден.')
        _log.info('пользовательский скилл удалён', extra={'user_id': safe_user, 'skill_id': skill_id})

    def _require_active(self) -> None:
        """Отклонить операцию при выключенных пользовательских скиллах."""
        if not self._policy.user_skills_active:
            raise InvalidCommandError(_DISABLED_MESSAGE)

    def _reserved_set(self) -> set[str]:
        """Вернуть нормализованный набор зарезервированных slug'ов."""
        reserved = self._reserved_names
        names = reserved if isinstance(reserved, Collection) else reserved()
        return {item.strip().lower() for item in names if isinstance(item, str) and item.strip()}

    async def _list_keys(self, user_id: str) -> list[str]:
        """Получить ключи префикса скиллов; ошибка S3 типизируется."""
        try:
            return await self._content.list_keys(user_skills_prefix(user_id))
        except Exception as exc:
            _log.error(
                'не удалось получить список пользовательских скиллов',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
            )
            raise SourceUnavailableError('Хранилище скиллов недоступно.') from exc

    async def _read_object(self, user_id: str, skill_id: str, key: str) -> str | None:
        """Прочитать объект скилла; ошибка S3 типизируется, отсутствие — `None`."""
        try:
            return await self._content.read_content(key)
        except Exception as exc:
            _log.error(
                'не удалось прочитать пользовательский скилл',
                extra={'user_id': user_id, 'skill_id': skill_id, 'error_type': type(exc).__name__},
            )
            raise SourceUnavailableError('Хранилище скиллов недоступно.') from exc

    async def _allocate_slug(self, user_id: str, name: str) -> str:
        """Подобрать свободный slug с учётом лимита и системных имён."""
        base = slugify_user_skill_name(name, fallback_seed=user_id)
        reserved = self._reserved_set()
        if base in reserved:
            raise InvalidCommandError('Название скилла совпадает с системным. Выберите другое название.')
        prefix = user_skills_prefix(user_id)
        existing = {slug for key in await self._list_keys(user_id) if (slug := _slug_from_key(key, prefix)) is not None}
        if len(existing) >= self._max_skills_per_user:
            raise InvalidCommandError('Достигнут лимит пользовательских скиллов.')
        if base not in existing:
            return base
        for suffix_index in range(2, self._max_skills_per_user + 2):
            suffix = f'-{suffix_index}'
            truncated = (
                base[: MAX_SKILL_SLUG_CHARS - len(suffix)].rstrip('-')
                if len(base) + len(suffix) > MAX_SKILL_SLUG_CHARS
                else base
            )
            candidate = f'{truncated}{suffix}'
            if not is_valid_user_skill_slug(candidate) or candidate in existing or candidate in reserved:
                continue
            return candidate
        raise InvalidCommandError('Не удалось подобрать уникальное имя скилла.')

    async def _write_skill(
        self,
        user_id: str,
        skill_id: str,
        fields: UserSkillFields,
        description: str,
        *,
        created: bool,
    ) -> UserSkillView:
        """Собрать `SKILL.md`, проверить сканером и записать объект с ревизией."""
        markdown = render_skill_markdown(fields, skill_id)
        _reject_skill_injection(markdown, user_id=user_id, skill_id=skill_id)
        key = user_skill_object_key(user_id, skill_id)
        try:
            await self._content.write_content(key, markdown)
        except Exception as exc:
            _log.error(
                'не удалось сохранить пользовательский скилл',
                extra={'user_id': user_id, 'skill_id': skill_id, 'error_type': type(exc).__name__},
            )
            raise SourceUnavailableError('Хранилище скиллов недоступно.') from exc
        revision = _revision(markdown)
        _log.info(
            'пользовательский скилл сохранён',
            extra={'user_id': user_id, 'skill_id': skill_id, 'revision': revision, 'is_created': created},
        )
        return UserSkillView(skill_id=skill_id, revision=revision, fields=fields, description=description)
