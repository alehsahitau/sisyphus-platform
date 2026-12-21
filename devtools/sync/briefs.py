"""Генерация sync-брифов для worker- и reviewer-субагентов."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from devtools.sync.errors import SyncConfigError
from devtools.sync.state import SyncState, state_summary

if TYPE_CHECKING:
    from devtools.sync.rules import ClusterRule, SyncRules

__all__ = ['render_briefs']

_TEMPLATES = Path(__file__).resolve().parent / 'templates'


def _render_template(name: str, replacements: dict[str, str]) -> str:
    raw = (_TEMPLATES / name).read_text(encoding='utf-8')
    for key, value in replacements.items():
        raw = raw.replace('{{' + key + '}}', value)
    if '{{' in raw or '}}' in raw:
        raise SyncConfigError(f'В шаблоне {name} остались неразрешённые плейсхолдеры')
    return raw


def _patterns(cluster: ClusterRule) -> str:
    return '\n'.join(f'- `{pattern}`' for pattern in cluster.patterns)


def _notes(cluster: ClusterRule) -> str:
    return '\n'.join(f'- {note}' for note in cluster.notes) or '- нет дополнительных заметок'


def _models(rules: SyncRules) -> str:
    labels = {
        'plan_reviewer': 'ревью плана',
        'worker': 'worker',
        'per_worker_reviewer': 'ревьюер worker',
        'final_acceptor': 'финальная приёмка',
        'fallback_acceptor': 'fallback приёмки',
    }
    return '\n'.join(f'- {labels.get(key, key)}: `{value}`' for key, value in rules.models.items())


def _snapshot_hint(state: SyncState) -> str:
    snap_root = Path(tempfile.gettempdir()) / 'sisyphus-sync'
    return (
        f'{snap_root} (команда `devtools.sync snapshot`): '
        f'снимки `{state.source_local_commit[:7]}`, `{state.source_remote_commit[:7]}` '
        'и diff-файлы; исходный репозиторий — только чтение'
    )


def _ensure_outside_repo(rules: SyncRules, out_dir: Path) -> Path:
    target = out_dir.expanduser().resolve()
    if target == rules.repo_root or rules.repo_root in target.parents:
        raise SyncConfigError(f'Каталог брифов не должен находиться внутри репозитория: {target}')
    return target


def render_briefs(rules: SyncRules, state: SyncState, out_dir: Path) -> list[Path]:
    """Записать `worker-common.md`, `reviewer-common.md`, `cluster-*.md`, `index.md`."""
    target = _ensure_outside_repo(rules, out_dir)
    target.mkdir(parents=True, exist_ok=True)
    summary = state_summary(state)
    snapshots = _snapshot_hint(state)
    written: list[Path] = []

    def write(name: str, content: str) -> None:
        path = target / name
        path.write_text(content, encoding='utf-8', newline='\n')
        written.append(path)

    worker = _render_template(
        'worker-common.md',
        {
            'PLATFORM_ROOT': str(rules.repo_root),
            'SOURCE_SNAPSHOTS': snapshots,
            'PLAN_FILE': str(target / 'index.md'),
            'WORKER_MODEL': rules.models.get('worker', 'не задана'),
        },
    )
    write('worker-common.md', worker)
    reviewer = _render_template(
        'reviewer-common.md',
        {'REVIEWER_MODEL': rules.models.get('per_worker_reviewer', 'не задана')},
    )
    write('reviewer-common.md', reviewer)
    rows: list[str] = []
    for cluster in rules.clusters:
        brief = _render_template(
            'cluster.md',
            {
                'CLUSTER_KEY': cluster.key,
                'CLUSTER_TITLE': cluster.title,
                'OWNED_PATTERNS': _patterns(cluster),
                'CLUSTER_NOTES': _notes(cluster),
                'STATE_SUMMARY': summary,
            },
        )
        write(f'cluster-{cluster.key}.md', brief)
        rows.append(f'| `{cluster.key}` | {cluster.title} | {len(cluster.patterns)} |')
    index = _render_template(
        'index.md',
        {
            'PLATFORM_ROOT': str(rules.repo_root),
            'SOURCE_REPO': str(rules.source_repo_path),
            'SOURCE_SNAPSHOTS': snapshots,
            'STATE_SUMMARY': summary,
            'MODELS': _models(rules),
            'CLUSTER_ROWS': '\n'.join(rows),
        },
    )
    write('index.md', index)
    return written
