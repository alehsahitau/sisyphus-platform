"""Серверная сборка и разбор `SKILL.md` пользовательского скилла.

Frontmatter всегда содержит только `name` (slug) и `description` (собранное
описание); тело — фиксированные секции `# Название`, `## Когда использовать`,
`## Как действовать`, `## Границы` и необязательную `## Проверка`. Пользователь
не управляет YAML-ключами, инструментами и дополнительными файлами.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from src.application.errors import InvalidCommandError
from src.application.user_skills.dto import (
    UserSkillFields,
    clean_multiline,
    clean_single_line,
    normalize_steps,
)

__all__ = [
    'MAX_SKILL_BOUNDARIES_CHARS',
    'MAX_SKILL_DESCRIPTION_CHARS',
    'MAX_SKILL_DESCRIPTION_LINE_CHARS',
    'MAX_SKILL_MARKDOWN_CHARS',
    'MAX_SKILL_NAME_CHARS',
    'MAX_SKILL_SLUG_CHARS',
    'MAX_SKILL_STEPS',
    'MAX_SKILL_STEP_CHARS',
    'MAX_SKILL_VERIFICATION_CHARS',
    'MAX_SKILL_WHEN_CHARS',
    'USER_SKILL_SLUG_PATTERN',
    'compose_skill_description',
    'is_valid_user_skill_slug',
    'normalize_user_skill_fields',
    'parse_skill_markdown',
    'render_skill_markdown',
    'slugify_user_skill_name',
    'validate_user_skill_slug',
]

MAX_SKILL_NAME_CHARS = 120
MAX_SKILL_DESCRIPTION_CHARS = 300
MAX_SKILL_WHEN_CHARS = 500
MAX_SKILL_STEPS = 20
MAX_SKILL_STEP_CHARS = 500
MAX_SKILL_BOUNDARIES_CHARS = 1500
MAX_SKILL_VERIFICATION_CHARS = 1500
#: Предел Agent Skills для frontmatter `description`.
MAX_SKILL_DESCRIPTION_LINE_CHARS = 1024
MAX_SKILL_MARKDOWN_CHARS = 12000
MAX_SKILL_SLUG_CHARS = 64

USER_SKILL_SLUG_PATTERN = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}$')
_INVALID_SKILL_FILE = 'Файл скилла повреждён или не соответствует формату.'
_FRONTMATTER = re.compile(r'^---\n(?P<front>.*?)\n---(?:\n|$)(?P<body>.*)$', re.DOTALL)
_COMPOSED_DESCRIPTION = re.compile(
    r'^(?P<description>.+)\. Используй, когда (?P<when_to_use>.+)\. '
    r'Не используй, когда (?P<when_not_to_use>.+)\.$',
    re.DOTALL,
)
_ALLOWED_FRONTMATTER_KEYS = frozenset({'name', 'description'})
_REQUIRED_SECTIONS = frozenset({'Когда использовать', 'Как действовать', 'Границы', 'Проверка'})
_MIN_QUOTED_CHARS = 2

_TRANSLIT: dict[str, str] = {
    'а': 'a',
    'б': 'b',
    'в': 'v',
    'г': 'g',
    'д': 'd',
    'е': 'e',
    'ё': 'e',
    'ж': 'zh',
    'з': 'z',
    'и': 'i',
    'й': 'y',
    'к': 'k',
    'л': 'l',
    'м': 'm',
    'н': 'n',
    'о': 'o',
    'п': 'p',
    'р': 'r',
    'с': 's',
    'т': 't',
    'у': 'u',
    'ф': 'f',
    'х': 'kh',
    'ц': 'ts',
    'ч': 'ch',
    'ш': 'sh',
    'щ': 'shch',
    'ъ': '',
    'ы': 'y',
    'ь': '',
    'э': 'e',
    'ю': 'yu',
    'я': 'ya',
    'і': 'i',
    'ї': 'yi',
    'є': 'ye',
    'ґ': 'g',
    'ў': 'u',
}

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'\bsk-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_-]{16,}\b'),
    re.compile(r'\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{30,}\b'),
    re.compile(r'-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----'),
    re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}'),
)
_SECRET_ASSIGNMENT = re.compile(
    r'(?i)\b(?:password|passwd|pwd|api[_-]?key|access[_-]?token|secret[_-]?key|token|токен|пароль)'
    r'\s*[:=]\s*["\']?(?P<value>[^\s"\'<>]{6,})'
)
_SECRET_PLACEHOLDERS = frozenset(
    {
        'example',
        'examples',
        'placeholder',
        'redacted',
        'changeme',
        'change-me',
        'password',
        'passwd',
        'secret',
        'token',
        'ваш',
        'ваш_ключ',
        'ключ',
        'пароль',
        'секрет',
        '...',
        '***',
        '****',
        'xxxx',
        'xxxxx',
    }
)
_SECRET_PLACEHOLDER_PREFIXES = ('<', '$', '{', '[', '%')


@dataclass(frozen=True, slots=True)
class _ParsedBody:
    """Разобранное тело `SKILL.md` до валидации полей."""

    title: str
    when_to_use: str
    steps_text: str
    boundaries: str
    verification: str


def is_valid_user_skill_slug(value: object) -> bool:
    """Проверить slug пользовательского скилла по безопасному шаблону."""
    return isinstance(value, str) and USER_SKILL_SLUG_PATTERN.fullmatch(value) is not None


def validate_user_skill_slug(skill_id: str) -> str:
    """Вернуть slug или отклонить недопустимый идентификатор до построения ключа."""
    if not is_valid_user_skill_slug(skill_id):
        raise InvalidCommandError('Недопустимый идентификатор скилла.')
    return skill_id


def slugify_user_skill_name(name: str, *, fallback_seed: str = '') -> str:
    """Собрать slug из человеческого названия: транслит кириллицы в kebab-case.

    При отсутствии пригодных символов возвращает детерминированный
    `skill-<8hex>` от переданного seed и названия.
    """
    lowered = name.casefold()
    transliterated = ''.join(_TRANSLIT.get(ch, ch) for ch in lowered)
    ascii_text = unicodedata.normalize('NFKD', transliterated).encode('ascii', 'ignore').decode('ascii')
    slug = re.sub(r'[^a-z0-9]+', '-', ascii_text).strip('-')
    slug = slug[:MAX_SKILL_SLUG_CHARS].rstrip('-')
    if slug:
        return slug
    digest = hashlib.sha256(f'{fallback_seed}\0{name}'.encode()).hexdigest()[:8]
    return f'skill-{digest}'


def _require_text(value: object, message: str) -> str:
    """Проверить, что поле пришло строкой."""
    if not isinstance(value, str):
        raise InvalidCommandError(message)
    return value


def _require_max_chars(value: str, limit: int, message: str) -> None:
    """Отклонить превышение лимита символов с безопасным сообщением."""
    if len(value) > limit:
        raise InvalidCommandError(message)


def _contains_secret(text: str) -> bool:
    """Найти типичные токены, приватные ключи и явные присваивания секретов."""
    if any(pattern.search(text) for pattern in _SECRET_PATTERNS):
        return True
    for match in _SECRET_ASSIGNMENT.finditer(text):
        if _is_placeholder_secret(match.group('value')):
            continue
        return True
    return False


def _is_placeholder_secret(value: str) -> bool:
    """Пропустить только точную заглушку или явную ссылку на переменную/шаблон."""
    lowered = value.casefold()
    stripped = lowered.strip('.,;:!?)]}>')
    if lowered.startswith(_SECRET_PLACEHOLDER_PREFIXES) or stripped.startswith(_SECRET_PLACEHOLDER_PREFIXES):
        return True
    return stripped in _SECRET_PLACEHOLDERS


def _escape_section_text(text: str) -> str:
    """Экранировать строки секции, которые парсер принял бы за заголовок Markdown.

    Обратная операция `_unescape_section_text`; экранируются строки с ведущим
    `#` или ведущей обратной косой чертой, чтобы roundtrip сохранял текст.
    """
    escaped: list[str] = []
    for raw_line in text.split('\n'):
        stripped = raw_line.lstrip(' ')
        if stripped.startswith(('#', '\\')):
            indent = raw_line[: len(raw_line) - len(stripped)]
            escaped.append(f'{indent}\\{stripped}')
        else:
            escaped.append(raw_line)
    return '\n'.join(escaped)


def _unescape_section_text(text: str) -> str:
    """Снять экранирование `_escape_section_text` со строк многострочной секции."""
    lines: list[str] = []
    for raw_line in text.split('\n'):
        stripped = raw_line.lstrip(' ')
        if stripped.startswith('\\'):
            indent = raw_line[: len(raw_line) - len(stripped)]
            lines.append(f'{indent}{stripped[1:]}')
        else:
            lines.append(raw_line)
    return '\n'.join(lines)


def normalize_user_skill_fields(fields: UserSkillFields) -> UserSkillFields:
    """Проверить поля формы, очистить управляющие символы и вернуть канонический DTO."""
    if not isinstance(fields, UserSkillFields):
        raise InvalidCommandError('Поля скилла должны иметь тип UserSkillFields.')
    normalized = _clean_fields(fields)
    _require_present_fields(normalized)
    _validate_field_limits(normalized)
    _reject_secrets(normalized)
    return normalized


def _clean_fields(fields: UserSkillFields) -> UserSkillFields:
    """Очистить типы и управляющие символы полей до проверки обязательности."""
    raw_steps = fields.steps
    if not isinstance(raw_steps, (str, Sequence)):
        raise InvalidCommandError('Шаги скилла должны быть строкой или списком строк.')
    return UserSkillFields(
        name=clean_single_line(_require_text(fields.name, 'Название скилла должно быть текстом.')),
        description=clean_single_line(_require_text(fields.description, 'Описание скилла должно быть текстом.')),
        when_to_use=clean_single_line(_require_text(fields.when_to_use, 'Условие применения должно быть текстом.')),
        when_not_to_use=clean_single_line(
            _require_text(fields.when_not_to_use, 'Условие неприменения должно быть текстом.')
        ),
        steps=normalize_steps(raw_steps),
        boundaries=clean_multiline(_require_text(fields.boundaries, 'Границы скилла должны быть текстом.')),
        verification=clean_multiline(_require_text(fields.verification, 'Проверка скилла должна быть текстом.')),
    )


def _require_present_fields(normalized: UserSkillFields) -> None:
    """Отклонить отсутствие обязательных полей и пустой/слишком длинный список шагов."""
    if not normalized.name:
        raise InvalidCommandError('Название скилла обязательно.')
    if not normalized.description:
        raise InvalidCommandError('Описание скилла обязательно.')
    if not normalized.when_to_use:
        raise InvalidCommandError('Условие применения скилла обязательно.')
    if not normalized.when_not_to_use:
        raise InvalidCommandError('Условие неприменения скилла обязательно.')
    if not normalized.steps:
        raise InvalidCommandError('Нужен хотя бы один шаг скилла.')
    if len(normalized.steps) > MAX_SKILL_STEPS:
        raise InvalidCommandError('Слишком много шагов скилла: допустимо не больше 20.')


def _validate_field_limits(normalized: UserSkillFields) -> None:
    """Отклонить превышение лимитов длины полей формы."""
    _require_max_chars(normalized.name, MAX_SKILL_NAME_CHARS, 'Название скилла длиннее 120 символов.')
    _require_max_chars(normalized.description, MAX_SKILL_DESCRIPTION_CHARS, 'Описание скилла длиннее 300 символов.')
    if len(normalized.when_to_use) > MAX_SKILL_WHEN_CHARS or len(normalized.when_not_to_use) > MAX_SKILL_WHEN_CHARS:
        raise InvalidCommandError('Условие применения или неприменения длиннее 500 символов.')
    if any(len(step) > MAX_SKILL_STEP_CHARS for step in normalized.steps):
        raise InvalidCommandError('Шаг скилла длиннее 500 символов.')
    _require_max_chars(normalized.boundaries, MAX_SKILL_BOUNDARIES_CHARS, 'Границы скилла длиннее 1500 символов.')
    _require_max_chars(normalized.verification, MAX_SKILL_VERIFICATION_CHARS, 'Проверка скилла длиннее 1500 символов.')


def _reject_secrets(normalized: UserSkillFields) -> None:
    """Отклонить скилл, в тексте которого есть похожие на секреты данные."""
    combined = '\n'.join(
        (
            normalized.name,
            normalized.description,
            normalized.when_to_use,
            normalized.when_not_to_use,
            *normalized.steps,
            normalized.boundaries,
            normalized.verification,
        )
    )
    if _contains_secret(combined):
        raise InvalidCommandError('Текст скилла содержит данные, похожие на секрет.')


def _compose_description(normalized: UserSkillFields) -> str:
    """Собрать frontmatter `description` из очищенных полей и проверить предел Agent Skills."""
    composed = (
        f'{normalized.description}. Используй, когда {normalized.when_to_use}. '
        f'Не используй, когда {normalized.when_not_to_use}.'
    )
    if len(composed) > MAX_SKILL_DESCRIPTION_LINE_CHARS:
        raise InvalidCommandError('Собранное описание скилла длиннее 1024 символов.')
    return composed


def compose_skill_description(fields: UserSkillFields) -> str:
    """Вернуть собранное описание для frontmatter после валидации полей."""
    return _compose_description(normalize_user_skill_fields(fields))


def render_skill_markdown(fields: UserSkillFields, skill_id: str) -> str:
    """Собрать `SKILL.md` строго по полям формы и вернуть текст в LF-формате."""
    slug = validate_user_skill_slug(skill_id)
    normalized = normalize_user_skill_fields(fields)
    description = _compose_description(normalized)
    quoted_description = json.dumps(description, ensure_ascii=False)
    steps_block = '\n'.join(f'{index}. {step}' for index, step in enumerate(normalized.steps, start=1))
    blocks = [
        f'# {normalized.name}',
        '## Когда использовать',
        normalized.when_to_use,
        '## Как действовать',
        steps_block,
        '## Границы',
    ]
    quoted_name = json.dumps(slug, ensure_ascii=False)
    if normalized.boundaries:
        blocks.append(_escape_section_text(normalized.boundaries))
    if normalized.verification:
        blocks.extend(('## Проверка', _escape_section_text(normalized.verification)))
    markdown = f'---\nname: {quoted_name}\ndescription: {quoted_description}\n---\n\n' + '\n\n'.join(blocks) + '\n'
    _require_max_chars(markdown, MAX_SKILL_MARKDOWN_CHARS, 'Скилл превышает допустимый размер 12000 символов.')
    return markdown


def _parse_frontmatter_scalar(raw_value: str) -> str:
    """Разобрать скаляр frontmatter: двойные/одинарные кавычки или простой текст."""
    value = raw_value.strip()
    if not value:
        return ''
    if value.startswith('"'):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            raise InvalidCommandError(_INVALID_SKILL_FILE) from None
        if not isinstance(parsed, str):
            raise InvalidCommandError(_INVALID_SKILL_FILE)
        return parsed
    if value.startswith("'"):
        if len(value) < _MIN_QUOTED_CHARS or not value.endswith("'"):
            raise InvalidCommandError(_INVALID_SKILL_FILE)
        return value[1:-1].replace("''", "'")
    return value


def _parse_frontmatter(front: str) -> dict[str, str]:
    """Разобрать плоский frontmatter только с `name` и `description`."""
    parsed: dict[str, str] = {}
    for line in front.split('\n'):
        if not line.strip():
            continue
        if ':' not in line:
            raise InvalidCommandError(_INVALID_SKILL_FILE)
        key, _separator, raw_value = line.partition(':')
        key = key.strip()
        if key not in _ALLOWED_FRONTMATTER_KEYS or key in parsed:
            raise InvalidCommandError(_INVALID_SKILL_FILE)
        parsed[key] = _parse_frontmatter_scalar(raw_value)
    if set(parsed) != _ALLOWED_FRONTMATTER_KEYS:
        raise InvalidCommandError(_INVALID_SKILL_FILE)
    return parsed


def _parse_body(body: str) -> _ParsedBody:
    """Разобрать заголовок и секции тела `SKILL.md`."""
    lines = body.split('\n')
    title: str | None = None
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in lines:
        if line.startswith('## '):
            heading = clean_single_line(line[3:])
            if heading not in _REQUIRED_SECTIONS or heading in sections:
                raise InvalidCommandError(_INVALID_SKILL_FILE)
            current = heading
            sections[heading] = []
            continue
        if line.startswith('# '):
            if title is not None or current is not None:
                raise InvalidCommandError(_INVALID_SKILL_FILE)
            title = clean_single_line(line[2:])
            continue
        if current is None:
            if line.strip():
                raise InvalidCommandError(_INVALID_SKILL_FILE)
            continue
        sections[current].append(line)
    if title is None or not title:
        raise InvalidCommandError(_INVALID_SKILL_FILE)
    return _ParsedBody(
        title=title,
        when_to_use=clean_single_line('\n'.join(sections.get('Когда использовать', []))),
        steps_text='\n'.join(sections.get('Как действовать', [])),
        boundaries=clean_multiline(_unescape_section_text('\n'.join(sections.get('Границы', [])))),
        verification=clean_multiline(_unescape_section_text('\n'.join(sections.get('Проверка', [])))),
    )


def parse_skill_markdown(skill_id: str, raw: str) -> tuple[UserSkillFields, str]:
    """Разобрать `SKILL.md` в поля формы и собранное описание frontmatter.

    Переживает CRLF, кавычки YAML и отсутствие необязательных секций. Чужой
    или повреждённый формат отклоняется `InvalidCommandError` без раскрытия
    содержимого файла.
    """
    slug = validate_user_skill_slug(skill_id)
    if not isinstance(raw, str):
        raise InvalidCommandError(_INVALID_SKILL_FILE)
    normalized_raw = raw.removeprefix('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    match = _FRONTMATTER.match(normalized_raw)
    if match is None:
        raise InvalidCommandError(_INVALID_SKILL_FILE)
    frontmatter = _parse_frontmatter(match.group('front'))
    if frontmatter['name'] != slug:
        raise InvalidCommandError(_INVALID_SKILL_FILE)
    description = frontmatter['description']
    if not description or '\n' in description or '\r' in description:
        raise InvalidCommandError(_INVALID_SKILL_FILE)
    description_match = _COMPOSED_DESCRIPTION.fullmatch(description)
    if description_match is None:
        raise InvalidCommandError(_INVALID_SKILL_FILE)
    body = _parse_body(match.group('body'))
    when_to_use = body.when_to_use or description_match.group('when_to_use')
    fields = normalize_user_skill_fields(
        UserSkillFields(
            name=body.title,
            description=description_match.group('description'),
            when_to_use=when_to_use,
            when_not_to_use=description_match.group('when_not_to_use'),
            steps=normalize_steps(body.steps_text),
            boundaries=body.boundaries,
            verification=body.verification,
        )
    )
    return fields, description
