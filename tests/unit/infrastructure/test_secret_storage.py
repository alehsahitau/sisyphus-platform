"""Шифрование секретов: формат `enc:`, KDF, загрузка env и политика имён."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import pytest

from src.infrastructure.config.env import load_env_files
from src.infrastructure.config.secrets import (
    APPLICATION_KEY_ENV,
    SecretsDecryptError,
    SecretsKeyMissingError,
    decrypt_environ,
    decrypt_value,
    encrypt_value,
    is_encrypted,
    looks_secret,
)
from src.infrastructure.search.settings import SearchConfig

if TYPE_CHECKING:
    from pathlib import Path

_KEY = 'correct horse battery staple'


@pytest.fixture(autouse=True)
def _master_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Мастер-ключ на время теста: окружение не должно течь наружу."""
    monkeypatch.setenv(APPLICATION_KEY_ENV, _KEY)


def test_roundtrip_hides_plaintext() -> None:
    """Шифротекст не содержит исходного значения и расшифровывается обратно."""
    token = encrypt_value('oc_sk_secret')

    assert is_encrypted(token)
    assert 'oc_sk_secret' not in token
    assert decrypt_value(token) == 'oc_sk_secret'


def test_plaintext_value_passes_through() -> None:
    """Значение без префикса читается как есть: переход постепенный."""
    assert decrypt_value('plain') == 'plain'
    assert encrypt_value('enc:already') == 'enc:already'


def test_missing_key_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без `APPLICATION_KEY` расшифровка падает с понятной причиной."""
    token = encrypt_value('secret')
    monkeypatch.delenv(APPLICATION_KEY_ENV)

    with pytest.raises(SecretsKeyMissingError, match=APPLICATION_KEY_ENV):
        decrypt_value(token, name='SEARCH_EXA_API_KEY')


def test_wrong_key_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Чужой ключ не даёт «мусор вместо секрета»."""
    token = encrypt_value('secret')
    monkeypatch.setenv(APPLICATION_KEY_ENV, 'another key')

    with pytest.raises(SecretsDecryptError, match='не подходит'):
        decrypt_value(token, name='SEARCH_EXA_API_KEY')


def test_decrypt_environ_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторная расшифровка окружения ничего не меняет."""
    environ = {'SEARCH_EXA_API_KEY': encrypt_value('secret'), 'PLAIN': 'x'}

    first = decrypt_environ(environ)
    second = decrypt_environ(environ)

    assert first == 1
    assert second == 0
    assert environ['SEARCH_EXA_API_KEY'] == 'secret'


def test_env_file_decrypts_on_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Загрузчик env-файлов отдаёт потребителям открытое значение."""
    monkeypatch.delenv('SISYPHUS_TEST_STORED_VALUE', raising=False)
    env_file = tmp_path / '.env.local'
    env_file.write_text(f'SISYPHUS_TEST_STORED_VALUE={encrypt_value("payload-value")}\n', encoding='utf-8')

    load_env_files((env_file,))

    assert os.environ['SISYPHUS_TEST_STORED_VALUE'] == 'payload-value'


def test_config_field_decrypts_from_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Значение из окружения (compose) расшифровывается при сборке конфигурации.

    Dotenv-источник отключён: личный `.env.local` стенда зашифрован своим ключом
    и к проверке process-env не относится.
    """
    monkeypatch.setattr(SearchConfig, 'env_files', ())
    monkeypatch.setenv('SEARCH_EXA_API_KEY', encrypt_value('secret'))

    config = SearchConfig()

    assert config.exa_api_key_value == 'secret'


@pytest.mark.parametrize(
    'name',
    [
        'SEARCH_EXA_API_KEY',
        'LLM_SERVER_PROVIDER__API_KEY',
        'SISYPHUS_BOOTSTRAP_PASSWORD',
        'MIGRATION_DATABASE_URL',
        'DATABASE_URL',
        'LLM_CUSTOM',
        'PHOENIX_API_KEY',
    ],
)
def test_secret_names_are_detected(name: str) -> None:
    """Секретные имена определяются по правилу, а не по файлу."""
    assert looks_secret(name) is True


@pytest.mark.parametrize(
    'name',
    [
        'POSTGRES_PASSWORD',
        'SISYPHUS_TEST_DATABASE_URL',
        'PHOENIX_SQL_DATABASE_URL',
        'LLM_OLLAMA__BASE_URL',
        'SEARCH_DDG_FALLBACK_BACKEND',
        'SISYPHUS_PDF_FONT_PATH',
    ],
)
def test_external_consumers_are_not_encrypted(name: str) -> None:
    """Переменные compose, тестов и путей остаются открытыми."""
    assert looks_secret(name) is False


def test_safe_dump_masks_encrypted_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Дамп конфигурации не показывает ни шифротекст, ни открытое значение."""
    monkeypatch.setattr(SearchConfig, 'env_files', ())
    monkeypatch.setenv('SEARCH_EXA_API_KEY', encrypt_value('secret'))
    config: Any = SearchConfig()

    dumped = str(config.safe_dump())

    assert 'secret' not in dumped
