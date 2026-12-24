"""Тесты проверки сетевого периметра из `rxconfig.py`.

Чистые функции проверяются без Reflex; отдельный subprocess-тест подтверждает,
что `REFLEX_*`-override не обходит allowlist на реальном пути импорта конфига.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.ui_reflex.runtime import framework_config
from src.ui_reflex.runtime.framework_config import (
    DEFAULT_BACKEND_PORT,
    DEFAULT_CORS_ORIGINS,
    parse_origin,
    parse_origins,
    validate_effective_origins,
)

_ROOT = Path(__file__).resolve().parents[3]


def test_default_cors_origins_only_local_backend_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """Дефолт не включает dev-фронтенд :3000: только loopback на порту backend."""
    monkeypatch.setattr(framework_config, '_EFFECTIVE_ORIGINS', None)
    monkeypatch.delenv('SISYPHUS_CORS_ALLOWED_ORIGINS', raising=False)

    expected = frozenset({f'http://localhost:{DEFAULT_BACKEND_PORT}', f'http://127.0.0.1:{DEFAULT_BACKEND_PORT}'})

    assert ':3000' not in DEFAULT_CORS_ORIGINS
    assert framework_config.allowed_origins() == expected


@pytest.mark.parametrize(
    'value',
    [
        '*',
        'https://*.example.com',
        'ftp://app.example.com',
        'app.example.com',
        'https://app.example.com/path',
        'https://app.example.com?debug=1',
        'https://app.example.com#frag',
        'https://user:secret@app.example.com',
        'https://app.example.com:not-a-port',
        'https://',
        '',
        '   ',
    ],
)
def test_parse_origin_rejects_unsafe_values(value: str) -> None:
    """Wildcard, path, query, userinfo и не-HTTP схемы отклоняются."""
    with pytest.raises(ValueError, match='SISYPHUS_CORS_ALLOWED_ORIGINS'):
        parse_origin(value, source='SISYPHUS_CORS_ALLOWED_ORIGINS')


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ('https://app.example.com', 'https://app.example.com'),
        ('https://app.example.com/', 'https://app.example.com'),
        ('  http://127.0.0.1:8913  ', 'http://127.0.0.1:8913'),
        ('http://localhost:8913', 'http://localhost:8913'),
        ('http://localhost:3000', 'http://localhost:3000'),
    ],
)
def test_parse_origin_normalizes(value: str, expected: str) -> None:
    """Пробелы и завершающий слэш нормализуются, порт сохраняется."""
    assert parse_origin(value, source='SISYPHUS_CORS_ALLOWED_ORIGINS') == expected


def test_parse_origins_dedupes_and_rejects_empty() -> None:
    """Дубликаты устраняются, пустой список — ошибка конфигурации."""
    assert parse_origins('https://a.example, https://a.example/,http://localhost:8913', source='src') == [
        'https://a.example',
        'http://localhost:8913',
    ]
    with pytest.raises(ValueError, match='не может быть пустым'):
        parse_origins(' , ', source='src')


def test_validate_effective_origins_accepts_list_and_string() -> None:
    """Effective-значение приходит и списком, и строкой из env."""
    assert validate_effective_origins(['https://a.example'], source='src') == ['https://a.example']
    assert validate_effective_origins('https://a.example,http://127.0.0.1:8913', source='src') == [
        'https://a.example',
        'http://127.0.0.1:8913',
    ]


@pytest.mark.parametrize('value', [None, 42, {}, [], ['*'], ['https://a.example/path']])
def test_validate_effective_origins_rejects_unsafe_effective_value(value: object) -> None:
    """Пустой/некорректный effective allowlist не пропускается."""
    with pytest.raises(ValueError, match='src'):
        validate_effective_origins(value, source='src')


def _import_config(env_overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Импортировать `rxconfig` в отдельном процессе без личного dotenv."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {'SISYPHUS_BACKEND_HOST', 'SISYPHUS_CORS_ALLOWED_ORIGINS', 'REFLEX_CORS_ALLOWED_ORIGINS'}
    }
    env.update(env_overrides)
    code = (
        'from src.infrastructure.config import env as env_module\n'
        'env_module.load_env_file = lambda: ()\n'
        'import rxconfig\n'
    )
    return subprocess.run(  # noqa: S603 - команда собрана локально в тесте
        [sys.executable, '-c', code],
        cwd=str(_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )


def test_reflex_env_override_cannot_open_wildcard_cors() -> None:
    """`REFLEX_CORS_ALLOWED_ORIGINS=*` валит импорт конфига, а не расширяет allowlist."""
    result = _import_config({'REFLEX_CORS_ALLOWED_ORIGINS': '*'})

    assert result.returncode != 0
    assert 'wildcard' in f'{result.stdout}{result.stderr}'


def test_reflex_env_override_still_goes_through_validation() -> None:
    """Корректный override проходит и действительно становится effective-значением."""
    result = _import_config(
        {
            'REFLEX_CORS_ALLOWED_ORIGINS': 'https://app.example.com',
            'SISYPHUS_CORS_ALLOWED_ORIGINS': 'https://other.example.com',
        }
    )

    assert result.returncode == 0, result.stderr
