"""Шаблоны клиентов: обязательные секции, без wildcard и внешних URL."""

from __future__ import annotations

import json
from pathlib import Path

from sisyphus_devtools import commands


def test_repository_templates_are_valid() -> None:
    result = commands.validate_all_clients()
    assert result.status == 'ok', result.details


def test_unknown_client_fails() -> None:
    result = commands.validate_client('unknown')
    assert (result.status, result.reason) == ('failed', 'unknown_client')


def test_wildcard_permission_rejected(tmp_path: Path) -> None:
    template = tmp_path / 'opencode.jsonc'
    template.write_text(
        json.dumps({'mcp': {'servers': {}}, 'permissions': [{'action': '*', 'effect': 'allow'}]}),
        encoding='utf-8',
    )
    result = commands.validate_client('opencode', file=template)
    assert result.status == 'failed'
    assert any('wildcard' in issue for issue in result.details['issues'])


def test_external_url_rejected(tmp_path: Path) -> None:
    template = tmp_path / 'opencode.jsonc'
    template.write_text(
        json.dumps({'mcp': {'servers': {'x': {'url': 'https://example.com/mcp'}}}}),
        encoding='utf-8',
    )
    result = commands.validate_client('opencode', file=template)
    assert result.status == 'failed'
    assert any('example.com' in issue for issue in result.details['issues'])


def test_v1_shape_warns(tmp_path: Path) -> None:
    template = tmp_path / 'opencode.jsonc'
    template.write_text(json.dumps({'mcp': {'phoenix': {'url': 'http://localhost:6006/mcp'}}}), encoding='utf-8')
    result = commands.validate_client('opencode', file=template)
    assert result.status == 'ok'
    assert result.details['warnings']


def test_validation_does_not_write(tmp_path: Path) -> None:
    template = tmp_path / 'claude.json'
    template.write_text(json.dumps({'mcpServers': {}}), encoding='utf-8')
    before = template.read_bytes()
    commands.validate_client('claude', file=template)
    assert template.read_bytes() == before
