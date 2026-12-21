"""Загрузка системных промптов продуктовых агентов из md-шаблонов `system/`.

Контракт:
    - Файл `system/<stem>.md` (для субагентов — `system/subagents/<parent>/<stem>.md`)
      обязан иметь frontmatter `name`/`version`/`description` и непустое тело.
    - Тело возвращается как есть: системный промпт не рендерится через
      `str.format`, фигурные скобки в тексте не интерпретируются.
    - Отсутствие файла, пустое тело, чужое `name` или битый frontmatter — ошибка
      на импорте `specs.py`: сборка реестра падает сразу, а не в рантайме
      (fail-closed, как опечатка ключа в `[subagent_prompts]`).
    - Чтение в текстовом режиме нормализует CRLF в LF.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from importlib.resources import files

import yaml

_FRONTMATTER_MARKER = '---'
_REQUIRED_KEYS = ('name', 'version', 'description')


@dataclass(frozen=True, slots=True)
class SystemPromptTemplate:
    """Распарсенный md-шаблон системного промпта.

    Attributes:
        name: Имя шаблона из frontmatter (совпадает со stem файла).
        version: Семантическая версия текста из frontmatter.
        description: Назначение шаблона из frontmatter.
        body: Текст системного промпта без frontmatter и граничных пустых строк.
    """

    name: str
    version: str
    description: str
    body: str


#: Обратный индекс «тело системного промпта → шаблон» для привязки версии в спане.
_TEMPLATE_BY_BODY: dict[str, SystemPromptTemplate] = {}


def parse_system_template(relpath: str, raw: str) -> SystemPromptTemplate:
    """Разобрать md-шаблон: frontmatter и тело.

    Raises:
        ValueError: Нет frontmatter, отсутствует обязательное поле, `name`
            не совпадает со stem файла или тело пустое.
    """
    stem = relpath.rsplit('/', 1)[-1]
    lines = raw.replace('\r\n', '\n').split('\n')
    if not lines or lines[0].strip() != _FRONTMATTER_MARKER:
        raise ValueError(f'шаблон системного промпта {relpath!r} должен начинаться с frontmatter "---"')

    closing = next((i for i, line in enumerate(lines[1:], start=1) if line.strip() == _FRONTMATTER_MARKER), None)
    if closing is None:
        raise ValueError(f'frontmatter шаблона {relpath!r} не закрыт строкой "---"')

    meta = yaml.safe_load('\n'.join(lines[1:closing]))
    if not isinstance(meta, dict):
        raise ValueError(f'frontmatter шаблона {relpath!r} не является отображением ключей')
    missing = [key for key in _REQUIRED_KEYS if not str(meta.get(key, '')).strip()]
    if missing:
        raise ValueError(f'frontmatter шаблона {relpath!r} без обязательных полей: {missing}')
    if str(meta['name']) != stem:
        raise ValueError(f'имя шаблона {relpath!r} ({meta["name"]!r}) не совпадает со stem файла ({stem!r})')

    body = '\n'.join(lines[closing + 1 :]).strip('\n')
    if not body.strip():
        raise ValueError(f'тело шаблона системного промпта {relpath!r} пустое')
    return SystemPromptTemplate(
        name=str(meta['name']),
        version=str(meta['version']),
        description=str(meta['description']),
        body=body,
    )


def read_system_template(relpath: str) -> SystemPromptTemplate:
    """Прочитать и разобрать md-шаблон системного промпта (без кэша).

    Raises:
        FileNotFoundError: Файл шаблона не найден в пакете.
        ValueError: Нарушен контракт шаблона (см. `parse_system_template`).
    """
    parts = relpath.split('/')
    parts[-1] = f'{parts[-1]}.md'
    resource = files(__package__).joinpath('system', *parts)
    if not resource.is_file():
        raise FileNotFoundError(f'файл системного промпта не найден: system/{relpath}.md')
    return parse_system_template(relpath, resource.read_text(encoding='utf-8'))


@cache
def _cached_template(relpath: str) -> SystemPromptTemplate:
    template = read_system_template(relpath)
    _TEMPLATE_BY_BODY[template.body] = template
    return template


def load_system_template(relpath: str) -> SystemPromptTemplate:
    """Вернуть шаблон системного промпта (кэшируется по пути)."""
    return _cached_template(relpath)


def resolve_system_template(body: str) -> SystemPromptTemplate | None:
    """Найти загруженный md-шаблон по телу системного промпта (для версии в трейсе)."""
    return _TEMPLATE_BY_BODY.get(body)


def load_system_prompt(relpath: str) -> str:
    """Вернуть тело системного промпта из `system/<relpath>.md` (кэшируется)."""
    return _cached_template(relpath).body


def clear_system_prompt_cache() -> None:
    """Сбросить кэш шаблонов (тесты и перечитывание файлов)."""
    _cached_template.cache_clear()


__all__ = [
    'SystemPromptTemplate',
    'clear_system_prompt_cache',
    'load_system_prompt',
    'load_system_template',
    'parse_system_template',
    'read_system_template',
    'resolve_system_template',
]
