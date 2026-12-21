"""Генерация sync-брифов worker/reviewer/кластеров."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from devtools.sync.briefs import render_briefs
from devtools.sync.errors import SyncConfigError

from tests.unit.devtools.sync_support import load_real_rules, make_state

if TYPE_CHECKING:
    from pathlib import Path


def test_render_briefs_writes_common_cluster_and_index_files(tmp_path: Path) -> None:
    rules = load_real_rules()
    state = make_state(
        source_local='a' * 40,
        source_remote='b' * 40,
        platform_synced='c' * 40,
        platform_previous='d' * 40,
        platform_mirror='e' * 64,
    )
    out = tmp_path / 'briefs'

    written = render_briefs(rules, state, out)

    names = {path.name for path in written}
    assert names == {
        'worker-common.md',
        'reviewer-common.md',
        'index.md',
        *{f'cluster-{cluster.key}.md' for cluster in rules.clusters},
    }
    assert all(path.is_file() for path in written)
    worker = (out / 'worker-common.md').read_text(encoding='utf-8')
    reviewer = (out / 'reviewer-common.md').read_text(encoding='utf-8')
    index = (out / 'index.md').read_text(encoding='utf-8')
    cluster_f = (out / 'cluster-F.md').read_text(encoding='utf-8')

    assert str(rules.repo_root) in worker
    assert rules.models['worker'] in worker
    assert rules.models['per_worker_reviewer'] in reviewer
    assert rules.models['final_acceptor'] in index
    assert rules.models['plan_reviewer'] in index
    assert '{{' not in worker + reviewer + index + cluster_f
    for cluster in rules.clusters:
        assert f'| `{cluster.key}` | {cluster.title} |' in index
    assert 'Worker Cluster F' in cluster_f
    assert 'a' * 7 in cluster_f
    assert 'e' * 7 in cluster_f


def test_render_briefs_rejects_output_inside_repo() -> None:
    rules = load_real_rules()
    state = make_state()
    inside = rules.repo_root / '.sync-briefs-should-not-exist'

    with pytest.raises(SyncConfigError, match='внутри репозитория'):
        render_briefs(rules, state, inside)

    assert not inside.exists()
