"""Команды `doctor`, `check` и `clients validate`.

Команды только читают и запускают существующие проверки проекта. Ни одна из них
не устанавливает пакеты, не правит конфиги клиентов и не убивает процессы.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sisyphus_devtools import db
from sisyphus_devtools.diagnostics import ui_preflight
from sisyphus_devtools.environment import (
    Environment,
    detect_environment,
    display_path,
    phoenix_health,
    port_state,
    repo_root,
    resource_dir,
    run,
)
from sisyphus_devtools.report import Check, Result, Status, worst
from sisyphus_devtools.sanitize import sanitize, sanitize_text

CLIENTS_DIR = resource_dir('clients')
PROFILES_PATH = resource_dir('config') / 'profiles.toml'
PYTEST_COUNTS = re.compile(r'(\d+) (passed|failed|skipped|error|errors)')
MAX_LOG_LINES = 400
GIT_INDEX_STAT_ARGS: tuple[str, ...] = ('diff', '--cached', 'HEAD', '--ignore-space-at-eol', '--stat')
GIT_INDEX_NAME_ARGS: tuple[str, ...] = ('diff', '--cached', 'HEAD', '--ignore-space-at-eol', '--name-only')
GIT_INDEX_TIMEOUT = 30.0
GIT_INDEX_SAMPLE_LIMIT = 5
GIT_INDEX_SUMMARY = re.compile(r'(\d+)\s+files?\s+changed')
GIT_INDEX_HINT = (
    'коммить только явными путями (`git add <путь>`), '
    'перед коммитом проверь `git diff --cached HEAD --ignore-space-at-eol`; '
    '`git status` здесь отражает индекс, а не дерево'
)

FAST_STEPS: tuple[tuple[str, list[str]], ...] = (
    ('lint', ['run', 'ruff', 'check', '.']),
    ('format', ['run', 'ruff', 'format', '--check', '.']),
    ('types', ['run', 'mypy', '--explicit-package-bases', 'src', 'tests']),
    ('tests', ['run', 'pytest', 'tests/unit', 'tests/contract', '-q']),
)
UI_STEPS: tuple[tuple[str, list[str]], ...] = (('ui', ['run', 'pytest', 'tests/e2e']),)
STEP_COMMANDS: dict[str, list[str]] = dict((*FAST_STEPS, *UI_STEPS))


@dataclass(frozen=True)
class Profile:
    """Проверка из `config/profiles.toml`: шаги, предусловия и таймаут."""

    operation: str
    steps: tuple[str, ...]
    requires: tuple[str, ...]
    timeout_seconds: float


def load_profile(scope: str) -> Profile:
    """Прочитать профиль проверки; неизвестные шаги — ошибка конфигурации."""
    with PROFILES_PATH.open('rb') as handle:
        data = tomllib.load(handle)
    section = data.get(scope)
    if not isinstance(section, dict):
        raise ValueError(f'в config/profiles.toml нет секции [{scope}]')
    raw_steps = section.get('steps')
    if not isinstance(raw_steps, list) or not raw_steps or not all(isinstance(item, str) for item in raw_steps):
        raise ValueError(f'[{scope}].steps должен быть непустым списком имён')
    unknown = [name for name in raw_steps if name not in STEP_COMMANDS]
    if unknown:
        raise ValueError(f'[{scope}].steps содержит неизвестные шаги: {", ".join(unknown)}')
    raw_requires = section.get('requires', [])
    if not isinstance(raw_requires, list) or not all(isinstance(item, str) for item in raw_requires):
        raise ValueError(f'[{scope}].requires должен быть списком имён')
    try:
        timeout_seconds = float(section.get('timeout_seconds', 900.0))
    except (TypeError, ValueError) as exc:
        raise ValueError(f'[{scope}].timeout_seconds должен быть числом') from exc
    operation = str(section.get('operation') or f'{scope}-check')
    return Profile(
        operation=operation,
        steps=tuple(raw_steps),
        requires=tuple(raw_requires),
        timeout_seconds=timeout_seconds,
    )


def _missing_requirements(profile: Profile) -> list[str]:
    """Инструменты, которых не хватает для профиля."""
    tools = detect_environment().tools
    return [name for name in profile.requires if name not in tools]


def _check(name: str, passed: bool, detail: str = '') -> Check:
    return Check(name=name, status='ok' if passed else 'failed', detail=detail)


def _tool_checks(env: Environment) -> list[Check]:
    checks: list[Check] = []
    for name in ('uv', 'git', 'make'):
        tool = env.tools.get(name)
        checks.append(_check(f'tool:{name}', tool is not None, tool.version if tool else 'не найден в PATH'))
    return checks


def _path_count_word(count: int) -> str:
    """Согласовать «путь» с числом в сообщении проверки."""
    if count % 10 == 1 and count % 100 != 11:
        return f'{count} путь'
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return f'{count} пути'
    return f'{count} путей'


def _git_index_paths(git: str, root: Path) -> list[str]:
    """Имена путей staged-диффа; пустой список, если git не ответил."""
    outcome = run([git, *GIT_INDEX_NAME_ARGS], cwd=root, timeout=GIT_INDEX_TIMEOUT)
    if outcome.returncode != 0 or outcome.timed_out:
        return []
    return [line.strip() for line in outcome.stdout.splitlines() if line.strip()]


def _git_index_check(env: Environment) -> Check:
    """Предупредить, что staged-индекс расходится с HEAD.

    Устаревший индекс на общем NTFS-дереве позволяет `git commit` молча вернуть
    уже сделанные фиксы: индекс хранит старую копию, а `git status` показывает
    индекс, а не рабочее дерево.
    """
    name = 'git:index'
    git = env.tools.get('git')
    if git is None:
        return Check(name=name, status='blocked', detail='git не найден: проверка индекса не выполнялась')
    root = env.repo_root
    if not (root / '.git').exists():
        return Check(name=name, status='skipped', detail=f'{display_path(root)} не git-репозиторий')
    outcome = run([git.path, *GIT_INDEX_STAT_ARGS], cwd=root, timeout=GIT_INDEX_TIMEOUT)
    if outcome.timed_out:
        return Check(name=name, status='blocked', detail=f'git diff не ответил за {GIT_INDEX_TIMEOUT:g} с')
    if outcome.returncode != 0:
        error = sanitize_text(outcome.combined)[-200:]
        return Check(name=name, status='blocked', detail=f'git diff exit={outcome.returncode}: {error}')
    if not outcome.stdout.strip():
        return Check(name=name, status='ok', detail='индекс совпадает с HEAD')
    paths = _git_index_paths(git.path, root)
    if paths:
        count = _path_count_word(len(paths))
        samples = ', '.join(paths[:GIT_INDEX_SAMPLE_LIMIT])
        extra = f'; примеры: {samples}'
    else:
        summary = GIT_INDEX_SUMMARY.search(outcome.stdout)
        count = _path_count_word(int(summary.group(1))) if summary else 'число путей неизвестно'
        extra = ''
    return Check(name=name, status='warn', detail=f'индекс расходится с HEAD ({count}): {GIT_INDEX_HINT}{extra}')


def _lock_checks(env: Environment) -> list[Check]:
    root = repo_root()
    projects: list[tuple[str, Path]] = [('root', root)]
    projects.append(('devtools', Path(__file__).resolve().parents[2]))
    uv = env.tools.get('uv')
    checks: list[Check] = []
    for name, directory in projects:
        lock = directory / 'uv.lock'
        if not lock.is_file():
            checks.append(_check(f'lock:{name}', False, 'uv.lock отсутствует'))
            continue
        if uv is None:
            checks.append(
                Check(
                    name=f'lock:{name}',
                    status='blocked',
                    detail='uv.lock есть, но uv не найден: проверка не выполнялась',
                )
            )
            continue
        outcome = run([uv.path, 'lock', '--check'], cwd=directory, timeout=60)
        detail = 'актуален' if outcome.returncode == 0 else sanitize_text(outcome.combined)[-200:]
        checks.append(_check(f'lock:{name}', outcome.returncode == 0, detail))
    return checks


def _runtime_checks(env: Environment) -> list[Check]:
    checks: list[Check] = [Check(name='ports', status='ok', detail=', '.join(f'{p}:{s}' for p, s in env.ports.items()))]
    try:
        with db.open_connection() as connection:
            checks.append(_check('postgres', True, f'{db.ping(connection)["latency_ms"]} ms'))
    except db.DatabaseUnavailableError as exc:
        checks.append(_check('postgres', False, str(exc)))
    health = phoenix_health()
    checks.append(
        Check(
            name='phoenix',
            status='ok' if health.get('reachable') else 'skipped',
            detail=f'reachable={health.get("reachable")} latency_ms={health.get("latency_ms")}',
        )
    )
    state_8913 = port_state(8913)
    checks.append(Check(name='port:8913', status='ok' if state_8913 == 'free' else 'skipped', detail=state_8913))
    return checks


def _client_checks() -> list[Check]:
    root = repo_root()
    candidates = {
        'opencode': root / 'opencode.jsonc',
        'claude': root / '.claude' / 'settings.json',
        'codex': root / '.codex' / 'config.toml',
    }
    return [
        Check(
            name=f'client:{name}',
            status='ok' if path.exists() else 'skipped',
            detail=f'{path.relative_to(root)}: {"present" if path.exists() else "not_configured"}',
        )
        for name, path in candidates.items()
    ]


def doctor() -> Result:
    """Показать окружение, git-индекс и доступность БД/Phoenix, ничего не меняя."""
    env = detect_environment()
    checks = [
        *_tool_checks(env),
        *_lock_checks(env),
        _git_index_check(env),
        *_runtime_checks(env),
        *_client_checks(),
    ]
    failed = [item for item in checks if item.status == 'failed']
    warned = [item for item in checks if item.status == 'warn']
    skipped = [item for item in checks if item.status == 'skipped']
    status: Status = worst([item.status for item in checks])
    reason = ''
    if status == 'failed':
        reason = 'required_check_failed'
    elif status == 'warn':
        reason = 'warning'
    elif status == 'skipped':
        reason = 'optional_check_skipped'
    return Result(
        operation='doctor',
        status=status,
        reason=reason,
        retryable=any(item.name == 'postgres' for item in failed),
        details=sanitize(
            {
                'environment': env.as_dict(),
                'checks': [item.as_dict() for item in checks],
                'warnings': [item.name for item in (*warned, *skipped)],
            }
        ),
    )


def _write_sanitized_log(directory: Path, name: str, output: str) -> Path:
    path = directory / f'{name}.log'
    lines = [sanitize_text(line) for line in output.splitlines()]
    if len(lines) <= MAX_LOG_LINES:
        kept = lines
    else:
        # Сохраняем начало и хвост: summary pytest и traceback живут в конце,
        # обрезка только головы делала артефакт непригодным для разбора.
        head = MAX_LOG_LINES // 2
        tail = MAX_LOG_LINES - head
        kept = [
            *lines[:head],
            f'…обрезано строк: {len(lines) - MAX_LOG_LINES}',
            *lines[-tail:],
        ]
    path.write_text('\n'.join(kept), encoding='utf-8')
    return path


def _counts(output: str) -> dict[str, int]:
    return {kind: int(count) for count, kind in PYTEST_COUNTS.findall(output)}


def _run_steps(steps: tuple[tuple[str, list[str]], ...], timeout: float) -> tuple[list[Check], list[Path]]:
    stamp = datetime.now(tz=UTC).strftime('%Y%m%dT%H%M%SZ')
    directory = repo_root() / 'logs' / 'devtools' / f'check-{stamp}'
    directory.mkdir(parents=True, exist_ok=True)
    uv = detect_environment().tools.get('uv')
    executable = uv.path if uv else 'uv'
    checks: list[Check] = []
    logs: list[Path] = []
    for name, tail in steps:
        outcome = run([executable, *tail], cwd=repo_root(), timeout=timeout)
        log = _write_sanitized_log(directory, name, outcome.combined)
        logs.append(log)
        status: Status = 'ok' if outcome.returncode == 0 and not outcome.timed_out else 'failed'
        detail = 'timeout' if outcome.timed_out else f'exit={outcome.returncode}'
        checks.append(
            Check(
                name=name,
                status=status,
                detail=detail,
                exit_code=outcome.returncode,
                log=str(log.relative_to(repo_root())),
            )
        )
    return checks, logs


def check(scope: str, timeout: float | None = None) -> Result:
    """Запустить быстрый контур или UI-приёмку с preflight.

    Таймаут по умолчанию берётся из `config/profiles.toml`; явный аргумент его
    перекрывает.
    """
    if scope not in {'fast', 'ui'}:
        return Result(operation='check', status='failed', reason='unknown_scope')
    try:
        profile = load_profile(scope)
    except (OSError, ValueError) as exc:
        return Result(
            operation=f'{scope}-check',
            status='failed',
            reason='profile_invalid',
            details={'error': str(exc)},
        )
    preflight: dict[str, Any] = {}
    if scope == 'ui':
        blocked, preflight = ui_preflight()
        if blocked is not None:
            return blocked
        from sisyphus_devtools.ui_session import read_lock

        preflight['mcp_session'] = read_lock()
    missing = _missing_requirements(profile)
    if missing:
        return Result(
            operation=profile.operation,
            status='blocked',
            reason='missing_requirement',
            details={'missing': missing, 'scope': scope, 'preflight': preflight},
        )
    effective_timeout = profile.timeout_seconds if timeout is None else timeout
    steps = tuple((name, STEP_COMMANDS[name]) for name in profile.steps)
    checks, logs = _run_steps(steps, effective_timeout)
    status = worst([item.status for item in checks])
    details: dict[str, Any] = {
        'scope': scope,
        'timeout_seconds': effective_timeout,
        'checks': [item.as_dict() for item in checks],
        'preflight': preflight,
    }
    for item, log in zip(checks, logs, strict=True):
        if item.name in {'tests', 'ui'}:
            text = log.read_text(encoding='utf-8', errors='replace')
            details.setdefault('pytest_counts', {}).update(_counts(text))
            if '…обрезано строк:' in text and not details.get('pytest_counts'):
                # Счётчики могли остаться за границей файла: не выдаём «0 тестов».
                details['pytest_counts_unavailable'] = True
    return Result(
        operation=profile.operation,
        status=status,
        reason='step_failed' if status == 'failed' else '',
        artifacts=[str(log.relative_to(repo_root())) for log in logs],
        details=details,
    )


def _strip_jsonc(text: str) -> str:
    without_block = re.sub(r'/\*.*?\*/', '', text, flags=re.DOTALL)
    return re.sub(r'(^|\s)//[^\n]*', r'\1', without_block)


def _load_jsonc(path: Path) -> dict[str, Any]:
    stripped = _strip_jsonc(path.read_text(encoding='utf-8'))
    loaded = json.loads(stripped)
    return loaded if isinstance(loaded, dict) else {}


def _flatten_keys(value: Any, prefix: str = '') -> list[str]:
    keys: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            keys.append(f'{prefix}{key}')
            keys.extend(_flatten_keys(item, f'{prefix}{key}.'))
    elif isinstance(value, list):
        for item in value:
            keys.extend(_flatten_keys(item, prefix))
    return keys


def _iter_urls(value: Any, path: str = '') -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            found.extend(_iter_urls(item, f'{path}.{key}' if path else str(key)))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_iter_urls(item, f'{path}[{index}]'))
    elif isinstance(value, str) and value.startswith(('http://', 'https://')):
        found.append((path, value))
    return found


def _check_permissions(payload: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    serialized = json.dumps(payload, ensure_ascii=False)
    if '"*"' in serialized:
        issues.append('разрешён wildcard "*" в правах')
    for path, url in _iter_urls(payload):
        if path.endswith('$schema') or path.endswith('.schema'):
            continue
        if 'localhost' not in url and '127.0.0.1' not in url:
            issues.append(f'внешний URL в шаблоне: {url} ({path})')
    return issues


def validate_client(client: str, file: Path | None = None) -> Result:
    """Проверить шаблон конфига клиента; ничего не записывать."""
    operation = 'clients-validate'
    if client not in {'opencode', 'opencode-v1', 'claude', 'codex'}:
        return Result(operation=operation, status='failed', reason='unknown_client', details={'client': client})
    path = (
        file
        or {
            'opencode': CLIENTS_DIR / 'opencode-v2.jsonc',
            'opencode-v1': CLIENTS_DIR / 'opencode-v1.jsonc',
            'claude': CLIENTS_DIR / 'claude.json',
            'codex': CLIENTS_DIR / 'codex.toml',
        }[client]
    )
    if not path.is_file():
        return Result(operation=operation, status='blocked', reason='template_missing', details={'path': str(path)})
    issues: list[str] = []
    warnings: list[str] = []
    try:
        if path.suffix == '.toml':
            text = path.read_text(encoding='utf-8')
            if '[mcp_servers.' not in text:
                issues.append('нет секции [mcp_servers.*]')
        else:
            payload = _load_jsonc(path)
            keys = _flatten_keys(payload)
            required = {
                'opencode': 'mcp.servers',
                'opencode-v1': 'mcp.',
                'claude': 'mcpServers',
                'codex': 'mcp_servers',
            }[client]
            looks_like_v1 = 'mcp' in keys and not any(key.startswith('mcp.servers') for key in keys)
            if not any(key.startswith(required) for key in keys) and not (client == 'opencode' and looks_like_v1):
                issues.append(f'нет обязательной секции {required}')
            if client == 'opencode' and looks_like_v1:
                warnings.append('конфиг похож на OpenCode v1: используйте --client opencode-v1')
            issues.extend(_check_permissions(payload))
    except (OSError, json.JSONDecodeError) as exc:
        return Result(
            operation=operation,
            status='failed',
            reason='template_invalid',
            details={'path': str(path), 'error': type(exc).__name__},
        )
    status: Status = 'ok' if not issues else 'failed'
    return Result(
        operation=operation,
        status=status,
        reason='template_invalid' if issues else '',
        details={
            'client': client,
            'path': display_path(path),
            'issues': issues,
            'warnings': warnings,
        },
    )


def validate_all_clients() -> Result:
    """Проверить все шаблоны и свести результат."""
    results = [validate_client(name) for name in ('opencode', 'opencode-v1', 'claude', 'codex')]
    status = worst([item.status for item in results])
    return Result(
        operation='clients-validate', status=status, details={'templates': [item.details for item in results]}
    )
