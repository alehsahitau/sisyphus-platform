"""Гигиена UI-каталога и ролей токенов: мёртвые записи не возвращаются.

Каталог i18n и словарь `TokenName` растут вместе с экранами, но удалённый
текст или роль легко забыть. Тест ищет использования ключей в Python, JS,
тестах и документации, а динамические семейства (коды ошибок, инструменты,
перечисления) перечисляет явным allow-list. Роль токена обязана иметь
потребителя в UI-коде, а не жить только в `design/tokens.py`.
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

from src.application.i18n import flatten_catalog
from src.ui_reflex.workspace.navigation import SECTION_REGISTRY

_ROOT = Path(__file__).resolve().parents[2]

#: Семейства ключей, которые собираются в рантайме из значений справочников.
_DYNAMIC_PREFIXES: tuple[str, ...] = (
    'errors.',
    'error_hints.',
    'error_reasons.',
    'chat.tool.',
    'chat.tool_error.',
    'chat.waiting.',
    'chat.reasoning_',
    'chat.degraded.',
    'goals.status.',
    'goals.reason.',
    'research.status.',
    'research.reason.',
    'notifications.kind.',
    'settings.palette_',
    'workspace.mcp.status_',
    'workspace.mcp.risk_',
)

#: Базовые ключи числовых форм: суффиксы `one`/`few`/`many` подставляет `plural`.
_DYNAMIC_PLURAL_BASES: tuple[str, ...] = (
    'chat.activity.attempts',
    'chat.fork_group.branches',
    'chat.activity.active_many',
    'chat.activity.active_many_short',
    'chat.activity.active_checks',
    'chat.activity.done_many',
    'chat.activity.done_many_short',
    'chat.activity.retry_suffix',
    'notifications.unread',
    'workspace.memory.skill_proposal_sources',
    'workspace.memory.skill_schedule_failures',
)

#: Отставные подписи ленты шагов и зарезервированный ключ перехода к
#: источникам до появления проверенной связи с шагом.
_RETIRED_KEYS: frozenset[str] = frozenset(
    {
        'chat.activity.cancelled_tail',
        'chat.activity.failed_with',
        'chat.activity.quoted_object',
        'chat.activity.step',
        'chat.activity.preview.open_sources',
    }
)

#: Явное исключение для ролей токенов: пустой список — каждая роль нужна UI.
ROLE_ALLOWLIST: frozenset[str] = frozenset()

_KEY_TOKEN = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+')


def _flatten_catalogs() -> dict[str, dict[str, str]]:
    """Прочитать оба поставленных каталога в плоские словари."""
    catalogs: dict[str, dict[str, str]] = {}
    for locale in ('ru', 'en'):
        data = tomllib.loads((_ROOT / 'config' / 'i18n' / f'{locale}.toml').read_text(encoding='utf-8'))
        catalogs[locale] = flatten_catalog(locale, data['catalogs'][locale])
    return catalogs


def _repo_tokens() -> set[str]:
    """Все литеральные ключи-подобные токены в Python, JS, тестах и справке."""
    tokens: set[str] = set()
    scopes = (
        ('src', ('.py',)),
        ('assets', ('.js',)),
        ('tests', ('.py',)),
        ('docs', ('.md',)),
    )
    for directory, suffixes in scopes:
        for path in (_ROOT / directory).rglob('*'):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            tokens.update(_KEY_TOKEN.findall(path.read_text(encoding='utf-8')))
    return tokens


def _dynamic_keys() -> set[str]:
    """Ключи динамических семейств и подписей разделов навигации."""
    return {spec.label_key for spec in SECTION_REGISTRY}


def test_catalog_has_no_dead_keys() -> None:
    """Каждый ключ каталога используется кодом, тестом, справкой или allow-list."""
    catalogs = _flatten_catalogs()
    keys = set(catalogs['ru'])
    assert keys == set(catalogs['en'])

    literal = _repo_tokens()
    used = set(keys) & literal
    dynamic = _dynamic_keys()
    dead: list[str] = []
    for key in sorted(keys - used - dynamic):
        if key in _RETIRED_KEYS:
            continue
        if any(key.startswith(prefix) for prefix in _DYNAMIC_PREFIXES):
            continue
        if any(key.startswith(f'{base}.') for base in _DYNAMIC_PLURAL_BASES):
            continue
        dead.append(key)
    assert dead == [], f'мёртвые ключи каталога: {dead[:40]}'


def test_token_roles_are_used_by_ui() -> None:
    """Каждая роль `TokenName` читается UI-компонентом или адаптером темы."""
    tree = ast.parse((_ROOT / 'src' / 'infrastructure' / 'config' / 'ui.py').read_text(encoding='utf-8'))
    names: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != 'TokenName':
            continue
        for item in node.body:
            if isinstance(item, ast.Assign) and isinstance(item.value, ast.Constant):
                names.append(str(item.value.value))
    assert names

    sources: list[str] = []
    for path in (_ROOT / 'src' / 'ui_reflex').rglob('*.py'):
        if path.as_posix().endswith('/design/tokens.py'):
            continue
        sources.append(path.read_text(encoding='utf-8'))
    text = '\n'.join(sources)
    unused = [name for name in names if name not in ROLE_ALLOWLIST and f'TOKENS.{name}' not in text]
    assert unused == [], f'роли токенов без потребителя: {unused}'
