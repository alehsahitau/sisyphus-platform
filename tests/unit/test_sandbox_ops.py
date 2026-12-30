"""Тесты операционного CLI `scripts/ops/sandbox_ops.py`."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from scripts.ops import sandbox_ops

from src.infrastructure.sandbox.contracts import CleanupReport, WorkspaceInventoryItem, WorkspaceKey
from src.infrastructure.sandbox.docker import DockerCli, DockerResult

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    import pytest

_PINNED_IMAGE = 'ghcr.io/example/sisyphus-sandbox@sha256:' + ('b' * 64)


class _StubProvider:
    name = 'docker'

    def __init__(self, *, errors: tuple[str, ...] = ()) -> None:
        self.items = [
            WorkspaceInventoryItem(
                name='sisyphus-sandbox-aaa',
                provider='docker',
                conversation_hash='aaa',
                user_hash='1111222233334444',
                running=True,
                created_at=100,
                expires_at=200,
                expired=True,
            ),
            WorkspaceInventoryItem(
                name='sisyphus-sandbox-bbb',
                provider='docker',
                conversation_hash='bbb',
                user_hash='5555666677778888',
                running=True,
                created_at=100,
                expires_at=999999,
                expired=False,
            ),
        ]
        self.reap_called = False
        self.removed_users: list[str] = []
        self.errors = errors

    def probe(self) -> None:
        return None

    def ensure(self, key: WorkspaceKey) -> Any:
        raise AssertionError(f'unexpected ensure({key})')

    def remove(self, key: WorkspaceKey) -> bool:
        del key
        return True

    def remove_user(self, user_id: str) -> int:
        self.removed_users.append(user_id)
        return 2

    def list_workspaces(self) -> tuple[WorkspaceInventoryItem, ...]:
        return tuple(self.items)

    def reap_expired(self) -> CleanupReport:
        self.reap_called = True
        return CleanupReport(
            provider='docker',
            removed_containers=1,
            removed_volumes=1,
            active_remaining=1,
            errors=self.errors,
        )


def test_sandbox_ops_readiness_json_and_env_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`readiness --env-file --probe-daemon --json` оценивает конфиг и никогда не разрешает prod при блокерах."""
    env_file = tmp_path / 'sandbox.env'
    env_file.write_text(
        f'SANDBOX_ENABLED=true\nSANDBOX_PROVIDER=docker\nSANDBOX_IMAGE={_PINNED_IMAGE}\n'
        'SANDBOX_DOCKER_RUNTIME=runsc\nSANDBOX_FALLBACK_TO_VFS=false\n',
        encoding='utf-8',
    )

    def fake_docker(
        args: Sequence[str], *, input_bytes: bytes | None = None, timeout: float | None = None
    ) -> DockerResult:
        del input_bytes, timeout
        call = tuple(args[1:])
        if call[:1] == ('info',):
            return DockerResult(
                0,
                json.dumps({'Runtimes': {'runsc': {}}, 'SecurityOptions': ['name=rootless']}).encode('utf-8'),
            )
        if call[:2] == ('image', 'inspect'):
            return DockerResult(0, json.dumps({'Config': {'User': '1000:1000'}}).encode('utf-8'))
        return DockerResult(0)

    rc = sandbox_ops.main(
        ['readiness', '--env-file', str(env_file), '--probe-daemon', '--json'],
        env={},
        docker=DockerCli(binary='docker', runner=fake_docker),
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out['production_allowed'] is False
    assert out['overall_status'] == 'blocked'
    blocker_codes = {item['code'] for item in out['blockers']}
    assert 'prod_ban_active' in blocker_codes
    assert 'volume_disk_quota_unverified' in blocker_codes

    missing_rc = sandbox_ops.main(['readiness', '--env-file', str(tmp_path / 'missing.env')], env={})
    assert missing_rc == 2
    assert 'ERROR:' in capsys.readouterr().err


def test_sandbox_ops_inventory_reap_and_cleanup_user(capsys: pytest.CaptureFixture[str]) -> None:
    """`inventory`, `reap --dry-run`, `reap` и `cleanup-user` не утекают сырым user_id и корректно кодируют статус."""
    stub = _StubProvider()

    assert sandbox_ops.main(['inventory', '--json'], env={}, provider=stub) == 0
    inv = json.loads(capsys.readouterr().out)
    assert inv['count'] == 2
    assert inv['expired_count'] == 1

    assert sandbox_ops.main(['reap', '--dry-run', '--json'], env={}, provider=stub) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry['dry_run'] is True
    assert dry['candidates'] == 1
    assert stub.reap_called is False

    assert sandbox_ops.main(['reap', '--json'], env={}, provider=stub) == 0
    reaped = json.loads(capsys.readouterr().out)
    assert reaped['removed_containers'] == 1
    assert reaped['removed_volumes'] == 1
    assert stub.reap_called is True

    # Ошибки очистки возвращают ненулевой exit code.
    err_stub = _StubProvider(errors=('vol-1: busy',))
    assert sandbox_ops.main(['reap', '--json'], env={}, provider=err_stub) == 1
    capsys.readouterr()

    # cleanup-user не печатает сырой user_id.
    raw_user = 'user-pii-raw-999'
    assert sandbox_ops.main(['cleanup-user', '--user-id', raw_user, '--json'], env={}, provider=stub) == 0
    captured = capsys.readouterr()
    assert raw_user not in captured.out
    assert raw_user not in captured.err
    payload = json.loads(captured.out)
    assert payload['removed_workspaces'] == 2
    assert len(payload['owner_hash']) == 12
    assert stub.removed_users == [raw_user]

    assert sandbox_ops.main(['cleanup-user', '--user-id', '   '], env={}, provider=stub) == 2
