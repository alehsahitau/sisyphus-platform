"""Загрузка и сопоставление правил синка из `sync_rules.toml`."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from devtools.sync.errors import SyncConfigError

__all__ = [
    'AdaptationNote',
    'ClusterRule',
    'ExcludedPattern',
    'RenameRule',
    'SyncRules',
    'expand_braces',
    'load_rules',
    'match_pattern',
]

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIN_BRACE_OPTIONS = 2


@dataclass(frozen=True, slots=True)
class ExcludedPattern:
    """Исключённый путь источника с причиной."""

    pattern: str
    reason: str


@dataclass(frozen=True, slots=True)
class RenameRule:
    """Замена имени/термина источника на платформенное."""

    source: str
    target: str
    note: str = ''


@dataclass(frozen=True, slots=True)
class AdaptationNote:
    """Подсказка по адаптации пути."""

    pattern: str
    note: str


@dataclass(frozen=True, slots=True)
class ClusterRule:
    """Кластер владения файлами для worker/ревьюера."""

    key: str
    title: str
    patterns: tuple[str, ...]
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SyncRules:
    """Полный набор правил синка, загруженный из TOML."""

    repo_root: Path
    source_repo_default: str
    source_origin_url: str
    source_branch: str
    source_watch_branches: tuple[str, ...]
    mirror_repo_default: str
    platform_remote_url: str
    platform_branch: str
    mirror_commit_name: str
    mirror_commit_email: str
    state_relative: str
    allowed_provenance: tuple[str, ...]
    forbidden_lexicon: tuple[str, ...]
    exclusions: tuple[ExcludedPattern, ...]
    renames: tuple[RenameRule, ...]
    adaptations: tuple[AdaptationNote, ...]
    clusters: tuple[ClusterRule, ...]
    default_cluster: str
    models: dict[str, str]
    raw_path: Path

    @property
    def state_path(self) -> Path:
        """Абсолютный путь состояния по умолчанию."""
        return (self.repo_root / self.state_relative).resolve()

    @property
    def source_repo_path(self) -> Path:
        """Путь исходного Sisyphus по умолчанию."""
        return _resolve_relative(self.repo_root, self.source_repo_default)

    @property
    def mirror_repo_path(self) -> Path:
        """Путь push-зеркала по умолчанию."""
        return _resolve_relative(self.repo_root, self.mirror_repo_default)

    def excluded_for(self, path: str) -> ExcludedPattern | None:
        """Вернуть правило исключения для пути или `None`."""
        for item in self.exclusions:
            if match_pattern(path, item.pattern):
                return item
        return None

    def is_allowed_provenance(self, path: str) -> bool:
        """Разрешён ли путь как провенанс или конфиг самого сканера."""
        return any(match_pattern(path, pattern) for pattern in self.allowed_provenance)

    def cluster_for(self, path: str) -> ClusterRule | None:
        """Подобрать кластер владения по шаблонам путей."""
        for cluster in self.clusters:
            if any(match_pattern(path, pattern) for pattern in cluster.patterns):
                return cluster
        return None

    def default_cluster_rule(self) -> ClusterRule:
        """Вернуть кластер по умолчанию (ошибка, если ключ неизвестен)."""
        for cluster in self.clusters:
            if cluster.key == self.default_cluster:
                return cluster
        raise SyncConfigError(f'В правилах нет default_cluster={self.default_cluster!r}')

    def adaptation_notes_for(self, path: str) -> tuple[str, ...]:
        """Вернуть подсказки адаптации для пути."""
        return tuple(item.note for item in self.adaptations if match_pattern(path, item.pattern))


def _resolve_relative(root: Path, raw: str) -> Path:
    value = Path(raw).expanduser()
    return value.resolve() if value.is_absolute() else (root / value).resolve()


def _str_list(source: dict[str, Any], key: str, *, context: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    value = source.get(key, list(default))
    if not isinstance(value, list):
        raise SyncConfigError(f'{context}.{key}: ожидается список непустых строк')
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise SyncConfigError(f'{context}.{key}: ожидается список непустых строк')
        items.append(item)
    return tuple(items)


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise SyncConfigError(f'{key}: отсутствует TOML-таблица')
    return value


def _required_str(section: dict[str, Any], key: str, *, context: str) -> str:
    value = section.get(key)
    if not isinstance(value, str):
        raise SyncConfigError(f'{context}.{key}: ожидается непустая строка')
    stripped = cast('str', value).strip()
    if not stripped:
        raise SyncConfigError(f'{context}.{key}: ожидается непустая строка')
    return stripped


def load_rules(repo_root: Path | None = None, path: Path | None = None) -> SyncRules:
    """Загрузить и провалидировать `sync_rules.toml`."""
    root = (repo_root or _DEFAULT_REPO_ROOT).resolve()
    rules_path = (path or (root / 'devtools' / 'sync' / 'sync_rules.toml')).resolve()
    if not rules_path.is_file():
        raise SyncConfigError(f'Не найден файл правил: {rules_path}')
    try:
        raw = tomllib.loads(rules_path.read_text(encoding='utf-8'))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SyncConfigError(f'Не удалось прочитать правила {rules_path}: {type(exc).__name__}') from exc
    if raw.get('schema_version') != 1:
        raise SyncConfigError('sync_rules.toml: поддерживается только schema_version = 1')

    source = _section(raw, 'source')
    mirror = _section(raw, 'mirror')
    state = _section(raw, 'state')
    scan = _section(raw, 'scan')
    plan = _section(raw, 'plan')
    models = _section(raw, 'models')

    exclusions = tuple(
        ExcludedPattern(
            pattern=_required_str(item, 'pattern', context='exclusions'),
            reason=_required_str(item, 'reason', context='exclusions'),
        )
        for item in _optional_tables(raw, 'exclusions')
    )
    renames = tuple(
        RenameRule(
            source=_required_str(item, 'source', context='renames'),
            target=_required_str(item, 'target', context='renames'),
            note=str(item.get('note', '')),
        )
        for item in _optional_tables(raw, 'renames')
    )
    adaptations = tuple(
        AdaptationNote(
            pattern=_required_str(item, 'pattern', context='adaptations'),
            note=_required_str(item, 'note', context='adaptations'),
        )
        for item in _optional_tables(raw, 'adaptations')
    )
    clusters: list[ClusterRule] = []
    for item in _optional_tables(raw, 'clusters'):
        key = _required_str(item, 'key', context='clusters')
        clusters.append(
            ClusterRule(
                key=key,
                title=_required_str(item, 'title', context=f'clusters.{key}'),
                patterns=_str_list(item, 'patterns', context=f'clusters.{key}'),
                notes=_str_list(item, 'notes', context=f'clusters.{key}'),
            )
        )
    if not clusters:
        raise SyncConfigError('sync_rules.toml: не задан ни один кластер')

    model_map: dict[str, str] = {}
    for key, value in models.items():
        if not isinstance(value, str) or not value.strip():
            raise SyncConfigError(f'models.{key}: ожидается непустая строка')
        model_map[key] = value.strip()

    return SyncRules(
        repo_root=root,
        source_repo_default=_required_str(source, 'repo_default', context='source'),
        source_origin_url=_required_str(source, 'origin_url', context='source'),
        source_branch=_required_str(source, 'branch', context='source'),
        source_watch_branches=_str_list(source, 'watch_branches', context='source'),
        mirror_repo_default=_required_str(mirror, 'repo_default', context='mirror'),
        platform_remote_url=_required_str(mirror, 'remote_url', context='mirror'),
        platform_branch=_required_str(mirror, 'branch', context='mirror'),
        mirror_commit_name=_required_str(mirror, 'commit_name', context='mirror'),
        mirror_commit_email=_required_str(mirror, 'commit_email', context='mirror'),
        state_relative=_required_str(state, 'path', context='state'),
        allowed_provenance=_str_list(scan, 'allowed_provenance', context='scan'),
        forbidden_lexicon=_str_list(scan, 'forbidden_lexicon', context='scan'),
        exclusions=exclusions,
        renames=renames,
        adaptations=adaptations,
        clusters=tuple(clusters),
        default_cluster=_required_str(plan, 'default_cluster', context='plan'),
        models=model_map,
        raw_path=rules_path,
    )


def _optional_tables(data: dict[str, Any], key: str) -> tuple[dict[str, Any], ...]:
    raw = data.get(key, [])
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise SyncConfigError(f'{key}: ожидается массив таблиц')
    return tuple(raw)


def expand_braces(pattern: str) -> tuple[str, ...]:
    """Развернуть простые `{a,b}` в шаблоне пути."""
    start = pattern.find('{')
    if start == -1:
        return (pattern,)
    end = pattern.find('}', start)
    if end == -1:
        return (pattern,)
    head, body, tail = pattern[:start], pattern[start + 1 : end], pattern[end + 1 :]
    options = body.split(',')
    if len(options) < _MIN_BRACE_OPTIONS:
        return (pattern,)
    result: list[str] = []
    for option in options:
        result.extend(expand_braces(f'{head}{option}{tail}'))
    return tuple(result)


@lru_cache(maxsize=512)
def _glob_pattern_regex(pattern: str) -> re.Pattern[str]:
    """Собрать regex из glob-шаблона: `**` проходит через `/`, `*` — нет."""
    parts: list[str] = ['^']
    index = 0
    length = len(pattern)
    while index < length:
        char = pattern[index]
        if char == '*':
            if index + 1 < length and pattern[index + 1] == '*':
                if index + 2 < length and pattern[index + 2] == '/':
                    parts.append('(?:.*/)?')
                    index += 3
                    continue
                parts.append('.*')
                index += 2
                continue
            parts.append('[^/]*')
            index += 1
            continue
        if char == '?':
            parts.append('[^/]')
            index += 1
            continue
        parts.append(re.escape(char))
        index += 1
    parts.append('$')
    return re.compile(''.join(parts))


def _normalize_path(path: str) -> str:
    normalized = path.replace('\\', '/')
    while normalized.startswith('./'):
        normalized = normalized[2:]
    return normalized


def match_pattern(path: str, pattern: str) -> bool:
    """Сопоставить путь с glob-шаблоном (с поддержкой `{a,b}` и `**`)."""
    normalized = _normalize_path(path)
    for variant in expand_braces(pattern):
        if _glob_pattern_regex(variant).match(normalized):
            return True
        if variant.endswith('/**') and normalized == variant[:-3]:
            return True
    return False
