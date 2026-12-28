"""Запуск E2E с изолированной БД и разбор `TARGET`.

Без `TARGET` запускается полный `tests/e2e`, с `TARGET` — nodeid/путь или
опция pytest (`-k expr`); `--require-ui` остаётся всегда, чтобы пропуск
предусловий не выглядел зелёным. Целевая БД берётся из
`SISYPHUS_E2E_DATABASE_URL` либо создаётся уникальной
`sisyphus_e2e_<pid>_<hex>` по `SISYPHUS_E2E_ADMIN_URL` со штатным release и
удаляется в `finally`; fallback на `DATABASE_URL`/dev запрещён.
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts._errors import sanitize_error  # noqa: E402 - sys.path настроен для прямого запуска
from scripts.dev import e2e_db  # noqa: E402 - импорт после настройки корня

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    'DEFAULT_TARGET',
    'build_child_env',
    'build_pytest_args',
    'main',
    'parse_target',
]

DEFAULT_TARGET = 'tests/e2e'
_EXPRESSION_OPTIONS = ('-k', '-m')
_QUOTED_LEN = 2


def _strip_quotes(value: str) -> str:
    if len(value) >= _QUOTED_LEN and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def parse_target(raw: str | None) -> list[str]:
    """Разобрать TARGET в аргументы pytest."""
    value = (raw or '').strip()
    if not value:
        return [DEFAULT_TARGET]
    if value.startswith('-'):
        for option in _EXPRESSION_OPTIONS:
            if value == option:
                return [option]
            if value.startswith(f'{option} '):
                expression = _strip_quotes(value[len(option) :].strip())
                return [option, expression] if expression else [option]
        return shlex.split(value)
    return value.split()


def build_pytest_args(raw: str | None) -> tuple[str, ...]:
    """Собрать argv для pytest: точечный selector либо полный `tests/e2e`."""
    target = parse_target(raw)
    if target[0].startswith('-'):
        return (DEFAULT_TARGET, *target, '--require-ui')
    return (*target, '--require-ui')


def _pytest_command(raw_target: str | None) -> list[str]:
    return [sys.executable, '-m', 'pytest', *build_pytest_args(raw_target)]


def build_child_env(
    target_dsn: str | None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Окружение pytest-прогона: target только в `SISYPHUS_E2E_DATABASE_URL`.

    Runtime-ключи (`DATABASE_URL` и др.) остаются пустыми: pytest-процесс не
    собирает контейнер, а его guard не должен принять `DATABASE_URL=target` за
    совпадение с dev. UI/worker получают полный target DSN через
    `tests/e2e/_harness.child_env()`.
    """
    env = e2e_db.scrub_db_env(environ, target_dsn=target_dsn, runtime_target=False)
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    return env


def _safe_message(exc: BaseException, *dsns: str) -> str:
    message = str(exc) or type(exc).__name__
    for dsn in dsns:
        if dsn:
            message = sanitize_error(RuntimeError(message), dsn)
    return message


def _write_error(message: str, *, prefix: str = '[e2e]') -> None:
    print(f'{prefix} {message}', file=sys.stderr)


def _run_with_target(target: str, command: list[str]) -> int:
    try:
        e2e_db.ensure_target_not_dev(target)
    except e2e_db.E2EDatabaseConfigError as exc:
        _write_error(_safe_message(exc, target))
        return 2
    return subprocess.call(  # noqa: S603 - фиксированная команда pytest, ввод пользователя не участвует
        command,
        cwd=ROOT,
        env=build_child_env(target),
    )


def _release_and_run(
    admin: str,
    target: str,
    dbname: str,
    command: list[str],
) -> tuple[int, BaseException | None]:
    try:
        e2e_db.run_release(target)
    except Exception as exc:  # noqa: BLE001 - код/причина release без DSN
        _write_error(f'release временной БД {dbname} не выполнен: {_safe_message(exc, admin, target)}')
        code = getattr(exc, 'returncode', 2)
        return (int(code) if isinstance(code, int) and code != 0 else 2), None
    try:
        return (
            subprocess.call(  # noqa: S603 - фиксированная команда pytest, ввод пользователя не участвует
                command,
                cwd=ROOT,
                env=build_child_env(target),
            ),
            None,
        )
    except BaseException as exc:  # noqa: BLE001 - cleanup обязан выполниться до проброса
        return 0, exc


def _drop_created_database(
    admin: str,
    target: str,
    dbname: str,
    *,
    primary_exc: BaseException | None,
    exit_code: int,
) -> int:
    try:
        e2e_db.drop_database(admin, dbname)
    except Exception as exc:  # noqa: BLE001 - cleanup не маскирует исходную ошибку теста
        _write_error(
            f'не удалось удалить временную БД {dbname}: {_safe_message(exc, admin, target)}',
            prefix='[e2e] внимание:',
        )
        if primary_exc is None and exit_code == 0:
            return 1
    return exit_code


def _run_with_admin_database(admin: str, command: list[str]) -> int:
    dbname = ''
    target = ''
    try:
        e2e_db.ensure_admin_not_dev(admin)
        dbname = e2e_db.new_database_name()
        target = e2e_db.with_database_name(admin, dbname)
        e2e_db.ensure_target_not_dev(target)
    except e2e_db.E2EDatabaseConfigError as exc:
        _write_error(_safe_message(exc, admin))
        return 2

    created = False
    exit_code = 2
    primary_exc: BaseException | None = None
    try:
        try:
            e2e_db.create_database(admin, dbname)
        except Exception as exc:  # noqa: BLE001 - инфраструктурная ошибка без traceback и DSN
            _write_error(f'не удалось создать временную БД {dbname}: {_safe_message(exc, admin, target)}')
        else:
            created = True
            exit_code, primary_exc = _release_and_run(admin, target, dbname, command)
    finally:
        if created:
            exit_code = _drop_created_database(
                admin,
                target,
                dbname,
                primary_exc=primary_exc,
                exit_code=exit_code,
            )
    if primary_exc is not None:
        raise primary_exc
    return exit_code


def main(argv: Sequence[str] | None = None) -> int:
    """Запустить pytest с разобранным TARGET и вернуть его код выхода."""
    parser = argparse.ArgumentParser(description='Точечный запуск E2E Sisyphus.')
    parser.add_argument('--target', default='', help='nodeid, путь или опция pytest (`-k expr`)')
    parser.add_argument('--dry-run', action='store_true', help='напечатать команду и выйти')
    args = parser.parse_args(argv)
    command = _pytest_command(args.target)
    if args.dry_run:
        print(' '.join(command))
        return 0
    try:
        target = e2e_db.target_dsn_from_env()
    except e2e_db.E2EDatabaseConfigError as exc:
        _write_error(_safe_message(exc))
        return 2
    if target:
        return _run_with_target(target, command)
    try:
        admin = e2e_db.admin_dsn_from_env()
    except e2e_db.E2EDatabaseConfigError as exc:
        _write_error(_safe_message(exc))
        return 2
    if admin:
        return _run_with_admin_database(admin, command)
    _write_error(e2e_db.skip_hint_message(), prefix='[e2e] внимание:')
    return subprocess.call(  # noqa: S603 - фиксированная команда pytest, ввод пользователя не участвует
        command,
        cwd=ROOT,
        env=build_child_env(None),
    )


if __name__ == '__main__':  # pragma: no cover - запуск процесса
    raise SystemExit(main())
