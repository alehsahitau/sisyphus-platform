"""Пользовательские Agent Skills: DTO формы, представление и нормализация ввода.

`UserSkillFields` — сырые поля формы (человеческое название, описание, условия,
шаги, границы, проверка). `UserSkillView` — прочитанный скилл с серверным slug,
ревизией и собранным описанием для frontmatter. Содержимое `SKILL.md` всегда
собирает сервер; клиент не задаёт permissions, scripts или include_tools.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from src.application.errors import InvalidCommandError

__all__ = [
    'UserSkillFields',
    'UserSkillSummary',
    'UserSkillView',
    'normalize_steps',
]

#: Маркер списка в строке шага (`- шаг`, `* шаг`, `1. шаг`, `1) шаг`).
_STEP_MARKER = re.compile(r'^(?:[-*•]|\d+[.)])(?:\s+|$)')

#: Управляющие/невидимые категории Unicode, которые вырезаются из ввода.
_CONTROL_CATEGORY_PREFIX = 'C'


def _strip_controls(text: str) -> str:
    """Удалить управляющие и невидимые символы Unicode, не трогая обычный текст."""
    return ''.join(ch for ch in text if not unicodedata.category(ch).startswith(_CONTROL_CATEGORY_PREFIX))


def clean_single_line(text: str) -> str:
    """Схлопнуть переводы строк, табы и пробелы в один пробел и убрать управляющие символы."""
    flattened = text.replace('\r\n', ' ').replace('\r', ' ').replace('\n', ' ').replace('\t', ' ')
    return ' '.join(_strip_controls(flattened).split())


def clean_multiline(text: str) -> str:
    """Нормализовать переводы строк, убрать управляющие символы и лишние пустые строки."""
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    lines = [_strip_controls(line.replace('\t', ' ')).rstrip() for line in normalized.split('\n')]
    result: list[str] = []
    previous_blank = True
    for line in lines:
        if not line.strip():
            if not previous_blank:
                result.append('')
            previous_blank = True
            continue
        result.append(line)
        previous_blank = False
    while result and not result[-1]:
        result.pop()
    return '\n'.join(result)


def normalize_steps(raw: str | Sequence[str]) -> tuple[str, ...]:
    """Развернуть шаги из строки формы или последовательности в кортеж однострочных шагов.

    Строки разбиваются по переводам строк, пустые строки и маркеры списка
    отбрасываются/снимаются. Возвращённый кортеж может быть пустым: минимум
    один шаг проверяет валидация полей сервиса.
    """
    lines: list[str] = []
    if isinstance(raw, str):
        lines.extend(raw.splitlines())
    elif isinstance(raw, Sequence):
        for item in raw:
            if not isinstance(item, str):
                raise InvalidCommandError('Шаг скилла должен быть текстом.')
            lines.extend(item.splitlines())
    else:
        raise InvalidCommandError('Шаги скилла должны быть строкой или списком строк.')
    steps: list[str] = []
    for line in lines:
        cleaned = clean_single_line(line)
        if not cleaned:
            continue
        without_marker = _STEP_MARKER.sub('', cleaned, count=1).strip()
        if without_marker:
            steps.append(without_marker)
    return tuple(steps)


@dataclass(frozen=True, slots=True)
class UserSkillFields:
    """Поля формы пользовательского скилла до серверной сборки `SKILL.md`."""

    name: str
    description: str
    when_to_use: str
    when_not_to_use: str
    steps: tuple[str, ...]
    boundaries: str = ''
    verification: str = ''

    @classmethod
    def from_form(
        cls,
        *,
        name: str,
        description: str,
        when_to_use: str,
        when_not_to_use: str,
        steps: str | Sequence[str],
        boundaries: str = '',
        verification: str = '',
    ) -> UserSkillFields:
        """Собрать DTO из полей формы, нормализовав шаги по строкам."""
        return cls(
            name=name,
            description=description,
            when_to_use=when_to_use,
            when_not_to_use=when_not_to_use,
            steps=normalize_steps(steps),
            boundaries=boundaries,
            verification=verification,
        )


@dataclass(frozen=True, slots=True)
class UserSkillView:
    """Пользовательский скилл для списка и формы редактирования.

    `description` — собранное сервером описание для frontmatter `SKILL.md`;
    сырое поле «что делает» доступно как `fields.description`. Сырой Markdown
    не хранится: предпросмотр строится через `render_skill_markdown`.
    """

    skill_id: str
    revision: str
    fields: UserSkillFields
    description: str

    @property
    def title(self) -> str:
        """Человеческое название скилла: заголовок первого уровня и поле формы `name`."""
        return self.fields.name

    @property
    def name(self) -> str:
        """Псевдоним человеческого названия для формы."""
        return self.fields.name

    @property
    def when_to_use(self) -> str:
        """Условие применения скилла."""
        return self.fields.when_to_use

    @property
    def when_not_to_use(self) -> str:
        """Условие неприменения скилла."""
        return self.fields.when_not_to_use

    @property
    def steps(self) -> tuple[str, ...]:
        """Шаги скилла."""
        return self.fields.steps

    @property
    def boundaries(self) -> str:
        """Границы действий скилла."""
        return self.fields.boundaries

    @property
    def verification(self) -> str:
        """Необязательная проверка результата."""
        return self.fields.verification


#: Псевдоним для списков UI: элемент списка совпадает с полным представлением.
UserSkillSummary = UserSkillView
