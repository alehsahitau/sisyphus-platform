"""Манифест состояния последнего синхронизированного среза."""

from __future__ import annotations

import re
import tomllib
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from pathlib import Path

from devtools.sync.errors import SyncConfigError

__all__ = ['SyncState', 'load_state', 'save_state', 'state_summary']

_SHA_RE = re.compile(r'^[0-9a-f]{40}(?:[0-9a-f]{24})?$')
_SHA1_LEN = 40
_SHA256_LEN = 64
_STATE_KEYS = (
    'source_common_base_commit',
    'source_local_commit',
    'source_remote_commit',
    'platform_previous_commit',
    'platform_synced_commit',
    'platform_mirror_commit',
)


@dataclass(frozen=True, slots=True)
class SyncState:
    """Зафиксированные SHA последнего синка."""

    updated_at: str
    source_common_base_commit: str
    source_local_commit: str
    source_remote_commit: str
    platform_previous_commit: str
    platform_synced_commit: str
    platform_mirror_commit: str

    def with_updates(self, **changes: str) -> SyncState:
        """Вернуть копию с обновлёнными полями и текущей датой UTC."""
        data = asdict(self)
        data.update(changes)
        data['updated_at'] = datetime.now(UTC).date().isoformat()
        return SyncState(**data)

    def as_dict(self) -> dict[str, str]:
        """JSON-совместимое представление."""
        return cast('dict[str, str]', asdict(self))


def _validate_sha(field: str, value: str, *, allow_sha256: bool = False) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise SyncConfigError(f'sync_state.{field}: ожидается полный SHA-1')
    if not allow_sha256 and len(value) != _SHA1_LEN:
        raise SyncConfigError(f'sync_state.{field}: ожидается SHA-1 (40 hex)')
    if allow_sha256 and len(value) not in {_SHA1_LEN, _SHA256_LEN}:
        raise SyncConfigError(f'sync_state.{field}: ожидается SHA-1 или SHA-256')
    return value


def load_state(path: Path) -> SyncState:
    """Прочитать `sync_state.toml` и проверить SHA-поля."""
    state_path = path.resolve()
    if not state_path.is_file():
        raise SyncConfigError(f'Не найден state-файл: {state_path}')
    try:
        raw = tomllib.loads(state_path.read_text(encoding='utf-8'))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SyncConfigError(f'Не удалось прочитать state {state_path}: {type(exc).__name__}') from exc
    if raw.get('schema_version') != 1:
        raise SyncConfigError('sync_state.toml: поддерживается только schema_version = 1')
    table = raw.get('state')
    if not isinstance(table, dict):
        raise SyncConfigError('sync_state.toml: отсутствует секция [state]')
    values: dict[str, str] = {}
    for key in _STATE_KEYS:
        value = table.get(key)
        if not isinstance(value, str):
            raise SyncConfigError(f'sync_state.{key}: отсутствует строка')
        values[key] = _validate_sha(key, value, allow_sha256=key == 'platform_mirror_commit')
    updated_at = table.get('updated_at')
    if not isinstance(updated_at, str) or not updated_at.strip():
        updated_at = datetime.now(UTC).date().isoformat()
    return SyncState(updated_at=updated_at, **values)


def save_state(path: Path, state: SyncState) -> None:
    """Атомарно записать state-файл с LF-окончаниями."""
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    _validate_sha('source_common_base_commit', state.source_common_base_commit)
    _validate_sha('source_local_commit', state.source_local_commit)
    _validate_sha('source_remote_commit', state.source_remote_commit)
    _validate_sha('platform_previous_commit', state.platform_previous_commit)
    _validate_sha('platform_synced_commit', state.platform_synced_commit)
    _validate_sha('platform_mirror_commit', state.platform_mirror_commit, allow_sha256=True)
    lines = [
        '# Состояние последнего синхронизированного среза Sisyphus.',
        '# Обновляется devtools.sync record после зелёных гейтов и push.',
        'schema_version = 1',
        '',
        '[state]',
        f'updated_at = "{state.updated_at}"',
    ]
    for key in _STATE_KEYS:
        lines.append(f'{key} = "{getattr(state, key)}"')
    payload = '\n'.join(lines) + '\n'
    temp = target.with_name(f'{target.name}.tmp')
    temp.write_text(payload, encoding='utf-8', newline='\n')
    temp.replace(target)


def state_summary(state: SyncState) -> str:
    """Короткая человекочитаемая сводка состояния для брифов и CLI."""
    return '\n'.join(
        (
            f'- обновлено: `{state.updated_at}`',
            f'- source base: `{state.source_common_base_commit[:12]}`',
            f'- source local: `{state.source_local_commit[:12]}`',
            f'- source remote: `{state.source_remote_commit[:12]}`',
            f'- platform previous: `{state.platform_previous_commit[:12]}`',
            f'- platform synced: `{state.platform_synced_commit[:12]}`',
            f'- platform mirror: `{state.platform_mirror_commit[:12]}`',
        )
    )


def state_with_date(state: SyncState, **changes: str) -> SyncState:
    """Обновить поля состояния с текущей датой UTC."""
    return replace(state, updated_at=datetime.now(UTC).date().isoformat(), **changes)


def parse_state_dict(data: dict[str, Any]) -> SyncState:
    """Собрать состояние из словаря (для тестов/CLI)."""
    values = {
        key: _validate_sha(key, str(data.get(key, '')), allow_sha256=key == 'platform_mirror_commit')
        for key in _STATE_KEYS
    }
    return SyncState(updated_at=str(data.get('updated_at') or datetime.now(UTC).date().isoformat()), **values)
