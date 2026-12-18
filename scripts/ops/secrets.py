"""Шифрование секретов в env-файлах (`enc:`), статус и расшифровка.

Зачем: файл стенда попадает в бэкапы, дампы, скриншоты и чужие руки. Значение
`enc:<token>` бесполезно без мастер-ключа `APPLICATION_KEY`, который живёт только
в окружении процесса.

Команды:
    status   — показать, какие секретные ключи зашифрованы (значения не печатаются);
    encrypt  — зашифровать открытые секреты на месте (plaintext-копия не остаётся);
    decrypt  — расшифровать на месте или в отдельный файл (значения не печатаются).

Имена переменных выбирает `looks_secret`: `*_API_KEY`, `*_TOKEN`, `*_SECRET`,
`*_PASSWORD`, `*_PASS`, `*_DSN`, `*_DATABASE_URL`, `DATABASE_URL`, `LLM_CUSTOM`.
Исключения (`POSTGRES_PASSWORD` и др.) читают compose и тесты до загрузчика.

Пример:
    APPLICATION_KEY=... uv run python scripts/ops/secrets.py encrypt environment/.env.local
    APPLICATION_KEY=... uv run python scripts/ops/secrets.py status environment/.env.local
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.infrastructure.config.secrets import (  # noqa: E402 - путь расширяется выше
    APPLICATION_KEY_ENV,
    SecretStorageError,
    decrypt_value,
    encrypt_value,
    is_encrypted,
    looks_secret,
)

__all__ = ['main']

#: Строка `KEY=value` без комментария; имя — как в шаблоне стенда.
_LINE = re.compile(r'^(?P<key>[A-Z][A-Z0-9_]*(?:__[A-Z0-9_]+)*)=(?P<value>.*)$')

#: Значение-заглушка шаблона: шифровать нечего.
_PLACEHOLDER = re.compile(r'^<.*>$')

#: Коды возврата: понятны и в Make, и в CI.
_OK = 0
_PLAINTEXT_FOUND = 1
_KEY_MISSING = 2
_IO_ERROR = 3

DEFAULT_FILES: tuple[str, ...] = ('environment/.env.local',)


def _read_lines(path: Path) -> list[str]:
    """Прочитать файл без нормализации переводов строк."""
    with path.open('r', encoding='utf-8', newline='') as handle:
        return handle.readlines()


def _write_lines(path: Path, lines: list[str]) -> None:
    """Записать файл с сохранением переводов строк; новый файл создаётся 0600."""
    mode = (path.stat().st_mode & 0o777) if path.exists() else 0o600
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(descriptor, 'w', encoding='utf-8', newline='') as handle:
        handle.writelines(lines)
    # os.open не меняет права существующего файла — фиксируем их явно.
    path.chmod(mode)


def _backup(path: Path) -> Path:
    """Сделать резервную копию рядом с файлом; имя содержит время.

    Копия создаётся 0600: в ней могут остаться открытые секреты до успешной
    перезаписи, поэтому читать её должен только владелец.
    """
    stamp = datetime.now(tz=UTC).strftime('%Y%m%d-%H%M%S')
    candidate = path.with_name(f'{path.name}.bak-{stamp}')
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f'{path.name}.bak-{stamp}-{counter}')
        counter += 1
    shutil.copy2(path, candidate)
    candidate.chmod(0o600)
    return candidate


def _iter_secret_lines(lines: list[str]) -> list[tuple[int, str, str]]:
    """Вернуть `(индекс строки, имя, значение)` для секретных ключей файла."""
    found: list[tuple[int, str, str]] = []
    for index, line in enumerate(lines):
        match = _LINE.match(line.rstrip('\r\n'))
        if match is None:
            continue
        key = match.group('key')
        if not looks_secret(key):
            continue
        found.append((index, key, match.group('value').strip()))
    return found


def _replace_value(line: str, value: str) -> str:
    """Подставить значение, сохранив перевод строки строки."""
    ending = '\r\n' if line.endswith('\r\n') else ('\n' if line.endswith('\n') else '')
    key = line.split('=', 1)[0]
    return f'{key}={value}{ending}'


def _resolve_files(raw: list[str]) -> list[Path]:
    """Развернуть аргументы в существующие файлы; по умолчанию — локальный стенд."""
    names = raw or list(DEFAULT_FILES)
    paths: list[Path] = []
    for name in names:
        path = Path(name)
        if not path.is_absolute():
            path = ROOT / path
        if not path.is_file():
            raise FileNotFoundError(f'файл не найден: {path}')
        paths.append(path)
    return paths


def _require_key() -> str:
    """Проверить наличие мастер-ключа до любых изменений."""
    value = os.getenv(APPLICATION_KEY_ENV, '').strip()
    if not value:
        raise SecretStorageError(f'{APPLICATION_KEY_ENV} не задан в окружении: шифрование недоступно.')
    return value


def _status(paths: list[Path]) -> int:
    """Показать состояние секретов; открытые секреты — повод для ошибки в CI."""
    plaintext = 0
    for path in paths:
        print(f'{path}:')
        for _, key, value in _iter_secret_lines(_read_lines(path)):
            if is_encrypted(value):
                print(f'  {key}: encrypted')
            elif not value or _PLACEHOLDER.match(value):
                print(f'  {key}: empty')
            else:
                print(f'  {key}: plaintext')
                plaintext += 1
    if plaintext:
        print(
            f'открытых секретов: {plaintext}. Зашифруйте: APPLICATION_KEY=... '
            'uv run python scripts/ops/secrets.py encrypt',
            file=sys.stderr,
        )
        return _PLAINTEXT_FOUND
    return _OK


def _encrypt(paths: list[Path], *, dry_run: bool) -> int:
    """Зашифровать открытые секреты на месте."""
    _require_key()
    for path in paths:
        lines = _read_lines(path)
        changed: list[tuple[int, str]] = []
        for index, key, value in _iter_secret_lines(lines):
            if is_encrypted(value) or not value or _PLACEHOLDER.match(value):
                continue
            lines[index] = _replace_value(lines[index], encrypt_value(value))
            changed.append((index, key))
        if not changed:
            print(f'{path}: нечего шифровать')
            continue
        if dry_run:
            print(f'{path}: будет зашифровано {len(changed)}: ' + ', '.join(key for _, key in changed))
            continue
        backup = _backup(path)
        try:
            _write_lines(path, lines)
        except BaseException:
            # Копия содержит открытые секреты: при сбое записи её нельзя оставлять.
            with suppress(OSError):
                backup.unlink()
            raise
        # Копия содержит открытые секреты: после успешной записи её нельзя
        # оставлять на диске, иначе шифрование файла не защищает значения.
        backup.unlink()
        print(f'{path}: зашифровано {len(changed)}: ' + ', '.join(key for _, key in changed))
    return _OK


def _decrypt(paths: list[Path], *, output: Path | None, dry_run: bool) -> int:
    """Расшифровать значения; по умолчанию — на месте, с резервной копией."""
    _require_key()
    if output is not None and len(paths) != 1:
        raise SecretStorageError('--output допустим только с одним файлом')
    for path in paths:
        lines = _read_lines(path)
        changed = 0
        for index, key, value in _iter_secret_lines(lines):
            if not is_encrypted(value):
                continue
            lines[index] = _replace_value(lines[index], decrypt_value(value, name=key))
            changed += 1
        if dry_run or (output is None and changed == 0):
            print(f'{path}: {"будет расшифровано" if dry_run else "нечего расшифровывать"} {changed}')
            continue
        if output is not None:
            _write_lines(output, lines)
            print(f'{path} -> {output}: расшифровано {changed}')
            continue
        backup = _backup(path)
        _write_lines(path, lines)
        print(f'{path}: расшифровано {changed}')
        print(f'  копия: {backup.name}')
    return _OK


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI."""
    parser = argparse.ArgumentParser(
        prog='secrets.py',
        description='Шифрование секретов в env-файлах (enc:, ключ — APPLICATION_KEY).',
    )
    sub = parser.add_subparsers(dest='command', required=True)
    for name, help_text in (
        ('status', 'показать, какие секреты зашифрованы'),
        ('encrypt', 'зашифровать открытые секреты'),
        ('decrypt', 'расшифровать значения'),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument('files', nargs='*', help='env-файлы; по умолчанию environment/.env.local')
        if name != 'status':
            command.add_argument('--dry-run', action='store_true', help='только показать план')
        if name == 'decrypt':
            command.add_argument('-o', '--output', type=Path, help='записать результат в отдельный файл')
    args = parser.parse_args(argv)

    try:
        paths = _resolve_files(list(args.files))
        if args.command == 'status':
            return _status(paths)
        if args.command == 'encrypt':
            return _encrypt(paths, dry_run=args.dry_run)
        return _decrypt(paths, output=args.output, dry_run=args.dry_run)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return _IO_ERROR
    except SecretStorageError as exc:
        print(str(exc), file=sys.stderr)
        return _KEY_MISSING
    except OSError as exc:
        print(f'{type(exc).__name__}: {exc.strerror or "ошибка файла"}', file=sys.stderr)
        return _IO_ERROR


if __name__ == '__main__':
    raise SystemExit(main())
