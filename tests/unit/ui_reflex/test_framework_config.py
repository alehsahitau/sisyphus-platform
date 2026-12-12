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

from src.ui_reflex.runtime.framework_config import parse_origin, parse_origins, validate_effective_origins

_ROOT = Path(__file__).resolve().parents[3]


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
    """Импортировать `rxconfig` в отдельном процессе с заданным окружением."""
    env = {**os.environ, **env_overrides}
    return subprocess.run(
        [sys.executable, '-c', 'import rxconfig'],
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
