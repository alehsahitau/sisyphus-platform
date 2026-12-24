"""Один backend-порт (`DEFAULT_BACKEND_PORT`) и отсутствие старого env-override."""

from __future__ import annotations

import re
from pathlib import Path

from src.ui_reflex.runtime.framework_config import DEFAULT_BACKEND_PORT

_ROOT = Path(__file__).resolve().parents[2]


def _source_files() -> list[Path]:
    files = [
        *sorted((_ROOT / 'src').rglob('*.py')),
        *sorted((_ROOT / 'scripts').rglob('*.py')),
        _ROOT / 'rxconfig.py',
        _ROOT / 'Dockerfile',
        *sorted((_ROOT / 'deploy').rglob('*')),
        *sorted((_ROOT / 'docs').rglob('*.md')),
        _ROOT / 'Makefile',
    ]
    return [path for path in files if path.is_file() and '__pycache__' not in str(path)]


def test_port_is_fixed_single_constant() -> None:
    """Порт backend зафиксирован константой 8913."""
    assert DEFAULT_BACKEND_PORT == 8913


def test_removed_backend_port_env_is_absent_from_runtime_and_docs() -> None:
    """`SISYPHUS_BACKEND_PORT` не читается в runtime/скриптах и не описан в наших доках."""
    offenders: list[str] = []
    for path in _source_files():
        relative = path.relative_to(_ROOT).as_posix()
        text = path.read_text(encoding='utf-8', errors='ignore')
        if 'SISYPHUS_BACKEND_PORT' in text:
            offenders.append(relative)
    assert offenders == [], f'старый env-порт остался в: {offenders}'


def test_dockerfile_and_nginx_use_same_backend_port() -> None:
    """`EXPOSE`/`HEALTHCHECK` образа и upstream nginx совпадают с константой."""
    dockerfile = (_ROOT / 'Dockerfile').read_text(encoding='utf-8')
    exposed = {int(port) for port in re.findall(r'(?m)^\s*EXPOSE\s+(\d+)\s*$', dockerfile)}
    health_ports = {int(port) for port in re.findall(r'127\.0\.0\.1:(\d+)/healthz', dockerfile)}
    nginx = (_ROOT / 'deploy' / 'nginx' / 'nginx.conf').read_text(encoding='utf-8')
    upstream_ports = {int(port) for port in re.findall(r'ui:(\d+)', nginx)}

    assert exposed == {DEFAULT_BACKEND_PORT}
    assert health_ports == {DEFAULT_BACKEND_PORT}
    assert upstream_ports == {DEFAULT_BACKEND_PORT}


def test_dev_scripts_import_port_constant_instead_of_literal() -> None:
    """`dev_stack` и `lan_run` берут порт из константы, а не копируют число."""
    for relative in ('scripts/dev/dev_stack.py', 'scripts/dev/lan_run.py'):
        text = (_ROOT / relative).read_text(encoding='utf-8')
        assert 'DEFAULT_BACKEND_PORT' in text, relative
        assert str(DEFAULT_BACKEND_PORT) not in text, relative
