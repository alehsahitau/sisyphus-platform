"""Dev-toolkit и его MCP-серверы не попадают в prod-контур."""

from __future__ import annotations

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
