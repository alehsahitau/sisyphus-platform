"""Все HTTP-клиенты runtime создаются фабрикой `src.infrastructure.http`.

Исключения — сам владелец фабрики, владелец guarded-транспортов HTTP-слоя и
синхронные benchmark-утилиты devtools, которые не обслуживают пользовательские
запросы и не читают секреты стенда.
Новый прямой `httpx.AsyncClient`/`httpx.Client`/`RetryTransport` вне списка
означает обход общей политики ретраев, TLS, пула и `trust_env=False`.
"""

from __future__ import annotations

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]

_DIRECT_CLIENT = re.compile(
    r'httpx\.(?:AsyncClient|Client|AsyncHTTPTransport|HTTPTransport)\s*\('
    r'|RetryTransport\s*\('
)

#: Разрешённые владельцы: путь от корня → причина исключения.
_ALLOWED: dict[str, str] = {
    'src/infrastructure/http/http_factory.py': 'единственный владелец фабрик HTTP-клиентов и RetryTransport',
    'src/infrastructure/http/transport_guard.py': 'владелец guarded-транспортов HTTP-слоя, проверяющих адрес каждого запроса',
    'devtools/bench/fetchers.py': 'синхронный benchmark-загрузчик оператора вне runtime, без пользовательских секретов',
    'devtools/bench/phoenix_api.py': 'минимальный синхронный benchmark-клиент Phoenix вне runtime',
}


_EXCLUDED_DIRS = frozenset({'.venv', 'venv', '__pycache__', 'node_modules'})


def _python_files() -> list[Path]:
    roots = ('src', 'scripts', 'devtools')
    files: list[Path] = []
    for root in roots:
        for path in sorted((_ROOT / root).rglob('*.py')):
            if _EXCLUDED_DIRS.intersection(path.relative_to(_ROOT).parts):
                continue
            files.append(path)
    return files


def test_direct_http_clients_are_allowlisted_with_reason() -> None:
    """Прямое создание httpx-клиента/транспорта допустимо только в allowlist."""
    offenders: list[str] = []
    for path in _python_files():
        relative = path.relative_to(_ROOT).as_posix()
        if relative in _ALLOWED:
            continue
        text = path.read_text(encoding='utf-8', errors='ignore')
        for number, line in enumerate(text.splitlines(), start=1):
            if _DIRECT_CLIENT.search(line):
                offenders.append(f'{relative}:{number}: {line.strip()}')
    assert offenders == [], 'прямые HTTP-клиенты вне фабрики:\n' + '\n'.join(offenders)


def test_http_client_allowlist_entries_exist() -> None:
    """Allowlist не копит удалённые файлы: каждое исключение проверяемо."""
    missing = [relative for relative in _ALLOWED if not (_ROOT / relative).is_file()]
    assert missing == []
    assert all(reason.strip() for reason in _ALLOWED.values())
