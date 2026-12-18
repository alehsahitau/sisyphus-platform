"""Подготовка и очистка sandbox-workspace для локального стенда.

Команды:
    prepare — собрать Docker-образ (или проверить E2B-доступность) и выполнить
              probe; `make up` вызывает её только при SANDBOX_ENABLED=true и
              игнорирует сбой (graceful degradation до VFS).
    prune   — удалить управляемые sandbox-контейнеры/volume-ы (Docker) или
              сохранённые песочницы (E2B). Явная деструктивная операция.
"""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING

from src.infrastructure.config.app_config import repo_root
from src.infrastructure.sandbox import SandboxConfig, make_workspace_provider
from src.infrastructure.sandbox.contracts import SandboxUnavailableError
from src.infrastructure.sandbox.docker import DockerWorkspaceProvider
from src.infrastructure.sandbox.e2b import E2BWorkspaceProvider

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['main', 'prepare', 'prune']


def prepare(config: SandboxConfig | None = None) -> int:
    """Подготовить выбранный провайдер: образ/daemon для Docker, ключ/SDK для E2B."""
    cfg = config or SandboxConfig.load()
    provider = make_workspace_provider(cfg)
    try:
        if isinstance(provider, DockerWorkspaceProvider):
            dockerfile = repo_root() / 'deploy' / 'sandbox' / 'Dockerfile'
            provider.build_image(context_dir=repo_root(), dockerfile=dockerfile)
        provider.probe()
    except SandboxUnavailableError as exc:
        print(f'[sandbox] недоступен: {exc}', file=sys.stderr)
        return 2
    state = 'включён' if cfg.enabled else 'выключен (SANDBOX_ENABLED=true — включить в worker/UI)'
    print(f'[sandbox] готов: provider={cfg.provider.value}, режим={state}')
    return 0


def prune(config: SandboxConfig | None = None) -> int:
    """Удалить управляемые песочницы/workspace-ы выбранного провайдера."""
    cfg = config or SandboxConfig.load()
    provider = make_workspace_provider(cfg)
    if isinstance(provider, (DockerWorkspaceProvider, E2BWorkspaceProvider)):
        try:
            removed = provider.prune()
        except SandboxUnavailableError as exc:
            print(f'[sandbox] очистка не удалась: {exc}', file=sys.stderr)
            return 2
        print(f'[sandbox] удалено объектов: {removed}')
        return 0
    print('[sandbox] провайдер не поддерживает prune', file=sys.stderr)
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    """CLI-точка входа `scripts.dev.sandbox_ctl`."""
    parser = argparse.ArgumentParser(description='Подготовка/очистка sandbox-workspace')
    parser.add_argument('command', choices=('prepare', 'prune'))
    args = parser.parse_args(argv)
    return prepare() if args.command == 'prepare' else prune()


if __name__ == '__main__':
    raise SystemExit(main())
