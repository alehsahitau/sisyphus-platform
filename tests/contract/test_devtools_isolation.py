"""Dev-toolkit и его MCP-серверы не попадают в prod-контур."""

from __future__ import annotations

import ast
from pathlib import Path

_FORBIDDEN_IN_SRC = ('sisyphus_devtools', 'postgres-mcp', 'docker-mcp')
_FORBIDDEN_IN_COMPOSE = ('postgres-mcp', 'docker-mcp', 'sisyphus_devtools')


def test_devtools_are_not_imported_by_product_sources() -> None:
    """`src/` не знает про dev-toolkit и его MCP-серверы."""
    offenders = [
        path
        for path in Path('src').rglob('*.py')
        if any(marker in path.read_text(encoding='utf-8', errors='replace') for marker in _FORBIDDEN_IN_SRC)
    ]

    assert not offenders, f'prod-код ссылается на dev-toolkit: {offenders}'


def test_compose_does_not_expose_dev_mcp_servers() -> None:
    """Compose поднимает только продукт; dev MCP запускаются клиентом локально."""
    compose = Path('docker-compose.yml').read_text(encoding='utf-8')

    assert not [marker for marker in _FORBIDDEN_IN_COMPOSE if marker in compose]


def test_sync_devtools_are_isolated_from_product_sources() -> None:
    """`devtools/sync` не импортирует `src`, а продуктовый код не знает про синк."""
    sync_files = sorted(Path('devtools/sync').rglob('*.py'))
    assert sync_files
    product_offenders = [
        path.as_posix()
        for path in Path('src').rglob('*.py')
        if 'devtools.sync' in path.read_text(encoding='utf-8', errors='replace')
        or 'devtools/sync' in path.read_text(encoding='utf-8', errors='replace')
    ]
    assert not product_offenders, f'prod-код ссылается на devtools.sync: {product_offenders}'

    import_offenders: list[str] = []
    for path in sync_files:
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and (node.module == 'src' or node.module.startswith('src.'))
            ):
                import_offenders.append(path.as_posix())
            if isinstance(node, ast.Import) and any(
                alias.name == 'src' or alias.name.startswith('src.') for alias in node.names
            ):
                import_offenders.append(path.as_posix())
    assert not import_offenders, f'devtools/sync импортирует src: {sorted(set(import_offenders))}'
