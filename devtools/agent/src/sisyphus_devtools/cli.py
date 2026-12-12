"""CLI toolkit: единый JSON-ответ и коды выхода."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sisyphus_devtools import commands, diagnostics, phoenix_read
from sisyphus_devtools.report import EXIT_CODES, Result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='sisyphus_devtools',
        description='Read-only диагностика Sisyphus для coding-agent.',
    )
    subparsers = parser.add_subparsers(dest='command', required=True)

    subparsers.add_parser('doctor', help='окружение, git-индекс, БД, Phoenix, порты, клиенты')

    check = subparsers.add_parser('check', help='быстрый контур или UI-приёмка')
    check.add_argument('--scope', choices=('fast', 'ui'), default='fast')
    check.add_argument(
        '--timeout',
        type=float,
        default=None,
        help='таймаут шага, сек; по умолчанию из config/profiles.toml',
    )

    phoenix = subparsers.add_parser('phoenix', help='read-only чтение трасс')
    phoenix_sub = phoenix.add_subparsers(dest='phoenix_command', required=True)
    phoenix_sub.add_parser('projects', help='список проектов')
    trace = phoenix_sub.add_parser('trace', help='спаны по run_id')
    trace.add_argument('--run-id', required=True)
    trace.add_argument('--project')
    trace.add_argument('--limit', type=int, default=1000)

    run = subparsers.add_parser('run', help='диагностика запуска')
    run_sub = run.add_subparsers(dest='run_command', required=True)
    diagnose = run_sub.add_parser('diagnose', help='статус, lease, seq')
    diagnose.add_argument('--run-id', required=True)
    bundle = run_sub.add_parser('bundle', help='санитизированный zip для review')
    bundle.add_argument('--run-id', required=True)
    bundle.add_argument('--output', type=Path)

    clients = subparsers.add_parser('clients', help='шаблоны конфигов клиентов')
    clients_sub = clients.add_subparsers(dest='clients_command', required=True)
    validate = clients_sub.add_parser('validate', help='проверить шаблон, не записывая')
    validate.add_argument('--client', choices=('opencode', 'opencode-v1', 'claude', 'codex'))
    validate.add_argument('--file', type=Path)

    ui = subparsers.add_parser('ui', help='браузерная сессия (lock и Playwright MCP)')
    ui_sub = ui.add_subparsers(dest='ui_command', required=True)
    ui_sub.add_parser('status', help='preflight UI и активный lock')
    ui_sub.add_parser('acquire', help='занять браузерную сессию')
    ui_sub.add_parser('release', help='снять свой lock')
    ui_sub.add_parser('mcp', help='stdio-обёртка Playwright MCP с общим lock')
    screenshot = ui_sub.add_parser('screenshot', help='снимок локального стенда в PNG')
    screenshot.add_argument('--url', required=True, help='адрес страницы (локальный стенд)')
    screenshot.add_argument('--out', type=Path, help='путь к PNG (по умолчанию logs/devtools/screenshots)')
    screenshot.add_argument('--viewport', default='1280x720', help='ШИРИНАxВЫСОТА, по умолчанию 1280x720')
    screenshot.add_argument('--full-page', action='store_true', help='снимать всю страницу, а не экран')
    screenshot.add_argument('--wait-selector', help='дождаться CSS-селектора перед снимком')
    screenshot.add_argument('--timeout', type=float, default=30.0, help='таймаут навигации, секунды')

    subparsers.add_parser('mcp', help='stdio MCP-сервер dev-toolkit')

    external = subparsers.add_parser('external', help='локальные MCP-серверы Postgres и Docker')
    external_sub = external.add_subparsers(dest='external_command', required=True)
    external_sub.add_parser('postgres', help='postgres-mcp в restricted-режиме (локальная БД)')
    external_sub.add_parser('docker', help='docker-mcp для локальных контейнеров')
    return parser


def _screenshot(args: argparse.Namespace) -> int:
    """Снять страницу стенда под общим браузерным lock.

    Lock тот же, что у MCP-сессии: одновременно с агентом снимок не снимается,
    иначе два браузера подерутся за стенд.
    """
    from sisyphus_devtools import ui_session
    from sisyphus_devtools.screenshot import CaptureRequest, capture, parse_viewport, resolve_output

    try:
        viewport = parse_viewport(args.viewport)
    except ValueError as exc:
        return Result(
            operation='ui-screenshot',
            status='failed',
            reason='invalid_request',
            details={'error': str(exc)},
        ).emit()
    held = ui_session.acquire('screenshot')
    if held.status != 'ok':
        return held.emit()
    try:
        request = CaptureRequest(
            url=args.url,
            out=resolve_output(args.out),
            viewport=viewport,
            full_page=bool(args.full_page),
            timeout_ms=max(1, int(float(args.timeout) * 1000)),
            wait_selector=args.wait_selector,
        )
        result = capture(request)
    finally:
        ui_session.release()
    return result.emit()


def main(argv: list[str] | None = None) -> int:
    """Разобрать аргументы, выполнить команду и вернуть код выхода."""
    args = _parser().parse_args(argv)
    result: Result
    if args.command == 'external':
        from sisyphus_devtools import mcp_proxy

        if args.external_command == 'postgres':
            mcp_proxy.run_postgres()
        else:
            mcp_proxy.run_docker()
        return 0
    if args.command == 'doctor':
        result = commands.doctor()
    elif args.command == 'check':
        result = commands.check(scope=args.scope, timeout=args.timeout)
    elif args.command == 'phoenix' and args.phoenix_command == 'projects':
        result = phoenix_read.projects()
    elif args.command == 'phoenix' and args.phoenix_command == 'trace':
        result = phoenix_read.trace(args.run_id, project=args.project, limit=args.limit)
    elif args.command == 'run' and args.run_command == 'diagnose':
        result = diagnostics.diagnose(args.run_id)
    elif args.command == 'run' and args.run_command == 'bundle':
        result = diagnostics.bundle(args.run_id, output_dir=args.output)
    elif args.command == 'clients':
        result = commands.validate_client(args.client, args.file) if args.client else commands.validate_all_clients()
    elif args.command == 'ui':
        from sisyphus_devtools import ui_session

        if args.ui_command == 'mcp':
            return ui_session.run_mcp()
        if args.ui_command == 'status':
            payload = ui_session.status()
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return EXIT_CODES.get(str(payload.get('status')), 1)
        if args.ui_command == 'screenshot':
            return _screenshot(args)
        result = ui_session.acquire() if args.ui_command == 'acquire' else ui_session.release()
    elif args.command == 'mcp':
        from sisyphus_devtools.mcpserver import main as run_server

        run_server()
        return 0
    else:  # pragma: no cover - argparse не пропускает неизвестные ветки
        result = Result(operation='unknown', status='failed', reason='unknown_command')
    return result.emit()
