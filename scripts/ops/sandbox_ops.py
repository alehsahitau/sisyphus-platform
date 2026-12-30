"""Операционный CLI проверки готовности, инвентаризации и очистки sandbox.

Команды работают только с локальной конфигурацией и локальным провайдером без
внешних сетевых или API-вызовов. Секреты и сырой `user_id` не печатаются в
stdout/stderr; ошибки санитизируются.

Коды выхода: 0 — успех/ready, 1 — blocked/failed/ошибка провайдера, 2 — ошибка конфига.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Прямой запуск кладёт scripts/ops в sys.path[0], где secrets.py затеняет stdlib secrets.
_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path[:] = [entry for entry in sys.path if Path(entry).resolve() != _SCRIPT_DIR]
sys.path.insert(0, str(_SCRIPT_DIR.parents[1]))

from dotenv import dotenv_values  # noqa: E402 - после настройки sys.path
from pydantic import ValidationError  # noqa: E402 - после настройки sys.path

import scripts._bootstrap  # noqa: E402, F401 - проверка корня до импорта src.*
from scripts._errors import sanitize_error  # noqa: E402 - после настройки sys.path
from src.infrastructure.masking import mask_text  # noqa: E402 - после настройки sys.path
from src.infrastructure.sandbox.contracts import (  # noqa: E402 - после настройки sys.path
    CleanupReport,
    SandboxUnavailableError,
    WorkspaceInventoryItem,
)
from src.infrastructure.sandbox.factory import make_workspace_provider  # noqa: E402 - после настройки sys.path
from src.infrastructure.sandbox.readiness import (  # noqa: E402 - после настройки sys.path
    ReadinessStatus,
    SandboxReadinessReport,
    evaluate_production_readiness,
    sandbox_config_from_env_for_readiness,
)
from src.infrastructure.sandbox.settings import SandboxConfig  # noqa: E402 - после настройки sys.path

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.infrastructure.sandbox.contracts import WorkspaceProvider
    from src.infrastructure.sandbox.docker import DockerCli

__all__ = ['main']

_OK = 0
_FAILED = 1
_CONFIG_ERROR = 2


def _safe_error(exc: BaseException) -> str:
    """Санитизировать ошибку CLI перед выводом в stderr."""
    return mask_text(sanitize_error(exc))


def _owner_digest(user_id: str) -> str:
    """Обезличенный префикс SHA-256 для отчёта cleanup-user без сырого user_id."""
    return hashlib.sha256(user_id.encode('utf-8')).hexdigest()[:12]


def _build_parser() -> argparse.ArgumentParser:
    """Собрать парсер CLI-подкоманд sandbox_ops."""
    parser = argparse.ArgumentParser(
        prog='sandbox_ops.py',
        description='Проверка production-готовности, инвентаризация и очистка sandbox workspace.',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    readiness = sub.add_parser('readiness', help='Оценить production-готовность и явные блокеры.')
    readiness.add_argument('--env-file', help='Путь к dotenv-файлу с SANDBOX_* для оценки.')
    readiness.add_argument('--probe-daemon', action='store_true', help='Проверить локальный Docker daemon и образ.')
    readiness.add_argument('--json', action='store_true', dest='as_json', help='Вывести отчёт в формате JSON.')

    inventory = sub.add_parser('inventory', help='Показать управляемые sandbox workspace и статус TTL.')
    inventory.add_argument('--env-file', help='Путь к dotenv-файлу с SANDBOX_*.')
    inventory.add_argument('--json', action='store_true', dest='as_json', help='Вывести результат в формате JSON.')

    reap = sub.add_parser('reap', help='Удалить истёкшие по TTL workspace (контейнеры, volumes, сессии).')
    reap.add_argument('--env-file', help='Путь к dotenv-файлу с SANDBOX_*.')
    reap.add_argument('--dry-run', action='store_true', help='Только показать кандидатов на удаление без изменений.')
    reap.add_argument('--json', action='store_true', dest='as_json', help='Вывести результат в формате JSON.')

    cleanup_user = sub.add_parser('cleanup-user', help='Удалить все sandbox workspace указанного владельца.')
    cleanup_user.add_argument('--user-id', required=True, help='Идентификатор владельца (не печатается в вывод).')
    cleanup_user.add_argument('--env-file', help='Путь к dotenv-файлу с SANDBOX_*.')
    cleanup_user.add_argument('--json', action='store_true', dest='as_json', help='Вывести результат в формате JSON.')
    return parser


def _load_candidate_env(base_env: Mapping[str, str], env_file: str | None) -> dict[str, str]:
    """Сформировать снимок окружения; при `--env-file` значения файла перекрывают `base_env`."""
    merged = dict(base_env)
    if not env_file:
        return merged
    path = Path(env_file)
    if not path.is_file():
        raise FileNotFoundError(f'env-файл не найден: {path}')
    raw = dotenv_values(path)
    merged.update({key: value for key, value in raw.items() if key and value is not None})
    return merged


def _load_config(base_env: Mapping[str, str], env_file: str | None) -> SandboxConfig:
    """Собрать `SandboxConfig` для операционной проверки и lifecycle-операций."""
    merged = _load_candidate_env(base_env, env_file)
    return sandbox_config_from_env_for_readiness(merged)


def _format_readiness_text(report: SandboxReadinessReport) -> str:
    """Отформатировать отчёт готовности в человекочитаемый текст."""
    lines = [
        f'overall_status: {report.overall_status.value}',
        f'production_allowed: {report.production_allowed}',
        f'provider: {report.provider}',
    ]
    for check in report.checks:
        code = f' [{check.blocker_code}]' if check.blocker_code else ''
        lines.append(f'- {check.name}: {check.status.value}{code} — {check.summary}')
        lines.extend(f'  * {detail}' for detail in check.details)
    return '\n'.join(lines)


def _serialize_inventory(items: list[WorkspaceInventoryItem], provider_name: str) -> dict[str, Any]:
    """Сериализовать инвентарь workspace без секретов и сырых user_id."""
    return {
        'provider': provider_name,
        'count': len(items),
        'expired_count': sum(1 for item in items if item.expired),
        'items': [
            {
                'name': item.name,
                'conversation_hash': item.conversation_hash,
                'user_hash': item.user_hash,
                'running': item.running,
                'expired': item.expired,
                'created_at': item.created_at,
                'expires_at': item.expires_at,
            }
            for item in items
        ],
    }


def _emit(payload: dict[str, Any], *, text: str, as_json: bool) -> None:
    """Вывести структурированный JSON или текст в stdout."""
    print(json.dumps(payload, ensure_ascii=False, indent=2) if as_json else text)


def _run_readiness(
    args: argparse.Namespace,
    config: SandboxConfig,
    *,
    docker: DockerCli | None,
) -> int:
    """Выполнить подкоманду `readiness`."""
    report = evaluate_production_readiness(config, probe_daemon=bool(args.probe_daemon), docker=docker)
    _emit(report.to_dict(), text=_format_readiness_text(report), as_json=bool(args.as_json))
    return _OK if report.overall_status == ReadinessStatus.READY else _FAILED


def _run_inventory(args: argparse.Namespace, active_provider: WorkspaceProvider) -> int:
    """Выполнить подкоманду `inventory`."""
    lister = getattr(active_provider, 'list_workspaces', None)
    if not callable(lister):
        print(f'ERROR: провайдер {active_provider.name!r} не поддерживает list_workspaces', file=sys.stderr)
        return _FAILED
    items = list(lister())
    payload = _serialize_inventory(items, active_provider.name)
    lines = [f'provider={active_provider.name} count={payload["count"]} expired={payload["expired_count"]}']
    for item in items:
        lines.append(
            f'- {item.name} user_hash={item.user_hash or "-"} running={item.running} '
            f'expired={item.expired} expires_at={item.expires_at}'
        )
    _emit(payload, text='\n'.join(lines), as_json=bool(args.as_json))
    return _OK


def _run_reap(args: argparse.Namespace, active_provider: WorkspaceProvider) -> int:
    """Выполнить подкоманду `reap` (в том числе `--dry-run`)."""
    if args.dry_run:
        lister = getattr(active_provider, 'list_workspaces', None)
        if not callable(lister):
            print(f'ERROR: провайдер {active_provider.name!r} не поддерживает dry-run inventory', file=sys.stderr)
            return _FAILED
        expired_items = [item for item in lister() if item.expired]
        payload = {
            'provider': active_provider.name,
            'dry_run': True,
            'candidates': len(expired_items),
            'names': [item.name for item in expired_items],
        }
        text = f'provider={active_provider.name} dry_run=true expired_candidates={len(expired_items)}'
        _emit(payload, text=text, as_json=bool(args.as_json))
        return _OK

    reaper = getattr(active_provider, 'reap_expired', None)
    if not callable(reaper):
        print(f'ERROR: провайдер {active_provider.name!r} не поддерживает reap_expired', file=sys.stderr)
        return _FAILED
    report = reaper()
    if not isinstance(report, CleanupReport):
        print('ERROR: неожиданный формат отчёта reap_expired', file=sys.stderr)
        return _FAILED
    payload = {
        'provider': report.provider,
        'dry_run': False,
        'removed_containers': report.removed_containers,
        'removed_volumes': report.removed_volumes,
        'removed_total': report.removed_total,
        'active_remaining': report.active_remaining,
        'errors': list(report.errors),
    }
    text = (
        f'provider={report.provider} removed_containers={report.removed_containers} '
        f'removed_volumes={report.removed_volumes} active_remaining={report.active_remaining} '
        f'errors={len(report.errors)}'
    )
    _emit(payload, text=text, as_json=bool(args.as_json))
    return _FAILED if report.errors else _OK


def _run_cleanup_user(args: argparse.Namespace, active_provider: WorkspaceProvider) -> int:
    """Выполнить подкоманду `cleanup-user` без раскрытия сырого `user_id`."""
    user_id = str(args.user_id).strip()
    if not user_id:
        print('ERROR: --user-id не может быть пустым', file=sys.stderr)
        return _CONFIG_ERROR
    removed = active_provider.remove_user(user_id)
    owner_hash = _owner_digest(user_id)
    payload = {'provider': active_provider.name, 'owner_hash': owner_hash, 'removed_workspaces': removed}
    text = f'provider={active_provider.name} owner_hash={owner_hash} removed_workspaces={removed}'
    _emit(payload, text=text, as_json=bool(args.as_json))
    return _OK


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    docker: DockerCli | None = None,
    provider: WorkspaceProvider | None = None,
) -> int:
    """Точка входа CLI `sandbox_ops.py`."""
    args = _build_parser().parse_args(argv)
    env_file = getattr(args, 'env_file', None)
    try:
        if args.command != 'readiness' and env is None and not env_file:
            config = SandboxConfig.load()
        else:
            source_env = os.environ if env is None else env
            config = _load_config(source_env, env_file)
    except (FileNotFoundError, OSError, ValidationError, ValueError) as exc:
        print(f'ERROR: {_safe_error(exc)}', file=sys.stderr)
        return _CONFIG_ERROR

    try:
        if args.command == 'readiness':
            return _run_readiness(args, config, docker=docker)
        active_provider = provider or make_workspace_provider(config, docker=docker)
        handlers = {
            'inventory': _run_inventory,
            'reap': _run_reap,
            'cleanup-user': _run_cleanup_user,
        }
        handler = handlers.get(args.command)
        return handler(args, active_provider) if handler is not None else _CONFIG_ERROR
    except (SandboxUnavailableError, OSError, ValueError) as exc:
        print(f'ERROR: {_safe_error(exc)}', file=sys.stderr)
        return _FAILED


if __name__ == '__main__':
    raise SystemExit(main())
