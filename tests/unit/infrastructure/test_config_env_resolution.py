"""Единый resolution окружения, typed runtime-переменные и base_dir конфигов."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from src.agent_core.persistence.settings import PersistenceConfig
from src.application.identity.auth import SESSION_RECHECK_SECONDS
from src.bootstrap.entrypoints import _common
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.env import repo_root, resolve_env_value
from src.infrastructure.config.runtime_env import RuntimeEnvConfig
from src.infrastructure.config.secrets import (
    APPLICATION_KEY_ENV,
    SecretsDecryptError,
    SecretsKeyMissingError,
    encrypt_value,
)
from src.ui_reflex.auth.http import cookie_secure

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_config_sources(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Не читать личный `.env.local` и сбрасывать кэш конфигов между тестами."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.setattr(RuntimeEnvConfig, 'env_files', ())
    for name in (
        'DATABASE_URL',
        'PERSISTENCE_DSN',
        'SISYPHUS_WORKER_LOCK_DSN',
        'SISYPHUS_SESSION_COOKIE_SECURE',
        'SISYPHUS_API_TOKEN_RECHECK_SECONDS',
        'SISYPHUS_PDF_FONT_PATH',
        'SISYPHUS_VERSION',
        'SISYPHUS_BOOTSTRAP_USERNAME',
        'SISYPHUS_BOOTSTRAP_PASSWORD',
        'SISYPHUS_BOOTSTRAP_USER_ID',
        'SISYPHUS_BOOTSTRAP_ROLE',
        'SISYPHUS_BOOTSTRAP_ALLOW_ADMIN',
    ):
        monkeypatch.delenv(name, raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def _clear_dsn_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ('DATABASE_URL', 'PERSISTENCE_DSN', 'SISYPHUS_WORKER_LOCK_DSN'):
        monkeypatch.delenv(name, raising=False)


def test_encrypted_process_env_is_decrypted_without_dotenv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`enc:` в окружении процесса расшифровывается без dotenv-файлов."""
    _clear_dsn_env(monkeypatch)
    monkeypatch.setenv(APPLICATION_KEY_ENV, 'master-key-for-test')
    token = encrypt_value('postgresql://user:pass@localhost:5432/db')
    monkeypatch.setenv('DATABASE_URL', token)
    monkeypatch.setattr(PersistenceConfig, 'env_base_dir', tmp_path)

    config = PersistenceConfig(dsn=None)

    assert config.resolved_raw_dsn() == 'postgresql://user:pass@localhost:5432/db'
    assert resolve_env_value('DATABASE_URL', base_dir=tmp_path) == 'postgresql://user:pass@localhost:5432/db'


def test_missing_application_key_error_names_env_variable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Без `APPLICATION_KEY` ошибка называет переменную, а не безымянный секрет."""
    _clear_dsn_env(monkeypatch)
    monkeypatch.setenv(APPLICATION_KEY_ENV, 'master-key-for-test')
    token = encrypt_value('postgresql://user:pass@localhost:5432/db')
    monkeypatch.delenv(APPLICATION_KEY_ENV)
    monkeypatch.setenv('DATABASE_URL', token)
    monkeypatch.setattr(PersistenceConfig, 'env_base_dir', tmp_path)

    with pytest.raises(SecretsKeyMissingError, match='DATABASE_URL'):
        resolve_env_value('DATABASE_URL', base_dir=tmp_path)
    with pytest.raises(SecretsKeyMissingError, match='DATABASE_URL'):
        PersistenceConfig(dsn=None).resolved_raw_dsn()


def test_wrong_application_key_error_names_env_variable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Чужой `APPLICATION_KEY` даёт ошибку с именем переменной, а не тихий мусор."""
    _clear_dsn_env(monkeypatch)
    monkeypatch.setenv(APPLICATION_KEY_ENV, 'first-master-key')
    token = encrypt_value('postgresql://user:pass@localhost:5432/db')
    monkeypatch.setenv(APPLICATION_KEY_ENV, 'another-master-key')
    monkeypatch.setenv('DATABASE_URL', token)
    monkeypatch.setattr(PersistenceConfig, 'env_base_dir', tmp_path)

    with pytest.raises(SecretsDecryptError, match='DATABASE_URL'):
        PersistenceConfig(dsn=None).resolved_raw_dsn()


def test_database_url_is_read_from_dotenv_local(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Запасной `DATABASE_URL` читается из `environment/.env.local`, как у конфигов."""
    _clear_dsn_env(monkeypatch)
    directory = tmp_path / 'environment'
    directory.mkdir()
    (directory / '.env.local').write_text(
        'DATABASE_URL=postgresql://user:pass@localhost:5432/from_dotenv\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(PersistenceConfig, 'env_base_dir', tmp_path)
    monkeypatch.setattr(PersistenceConfig, 'env_files', ('environment/.env',))

    assert resolve_env_value('DATABASE_URL', base_dir=tmp_path) == 'postgresql://user:pass@localhost:5432/from_dotenv'
    assert PersistenceConfig(dsn=None).resolved_raw_dsn() == 'postgresql://user:pass@localhost:5432/from_dotenv'


def test_process_env_wins_over_dotenv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Переменная процесса сильнее dotenv-файла и расшифровывается при чтении."""
    _clear_dsn_env(monkeypatch)
    directory = tmp_path / 'environment'
    directory.mkdir()
    (directory / '.env.local').write_text(
        'DATABASE_URL=postgresql://user:pass@localhost:5432/from_file\n',
        encoding='utf-8',
    )
    monkeypatch.setenv(APPLICATION_KEY_ENV, 'master-key-for-test')
    monkeypatch.setenv('DATABASE_URL', encrypt_value('postgresql://user:pass@localhost:5432/from_process'))
    monkeypatch.setattr(PersistenceConfig, 'env_base_dir', tmp_path)
    monkeypatch.setattr(PersistenceConfig, 'env_files', ('environment/.env',))

    assert resolve_env_value('DATABASE_URL', base_dir=tmp_path) == 'postgresql://user:pass@localhost:5432/from_process'
    assert PersistenceConfig(dsn=None).resolved_raw_dsn() == 'postgresql://user:pass@localhost:5432/from_process'


def test_lock_dsn_uses_resolver_and_decrypts(monkeypatch: pytest.MonkeyPatch) -> None:
    """`SISYPHUS_WORKER_LOCK_DSN` проходит resolver и `enc:`-расшифровку."""
    _clear_dsn_env(monkeypatch)
    monkeypatch.setenv(APPLICATION_KEY_ENV, 'master-key-for-test')
    monkeypatch.setenv('SISYPHUS_WORKER_LOCK_DSN', encrypt_value('postgresql://lock@db:5432/app'))

    assert _common._lock_dsn(object()) == 'postgresql://lock@db:5432/app'

    monkeypatch.delenv(APPLICATION_KEY_ENV)
    with pytest.raises(SecretsKeyMissingError, match='SISYPHUS_WORKER_LOCK_DSN'):
        _common._lock_dsn(object())


def test_base_config_resolves_toml_from_repo_root_when_cwd_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Запуск из другого cwd не теряет `config/*.toml` поставки."""
    from src.agent_core.agents.settings import AgentRuntimeConfig  # noqa: PLC0415 - импорт по месту

    monkeypatch.delenv('APP_CONFIG_DIR', raising=False)
    monkeypatch.chdir(tmp_path)
    clear_config_cache()

    config = AgentRuntimeConfig.load()

    assert BaseAppConfig.resolve_base_dir() == repo_root()
    assert config.capabilities.summarization is True
    assert config.capabilities.summarization_trigger == 40


def test_app_config_dir_remains_explicit_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`APP_CONFIG_DIR` явно переопределяет каталог TOML и не ломает контракт."""
    from src.agent_core.agents.settings import AgentRuntimeConfig  # noqa: PLC0415 - импорт по месту

    config_dir = tmp_path / 'config'
    config_dir.mkdir()
    (config_dir / 'agents.toml').write_text(
        '[capabilities]\nsummarization = true\nsummarization_trigger = 77\n',
        encoding='utf-8',
    )
    monkeypatch.setenv('APP_CONFIG_DIR', str(tmp_path))
    clear_config_cache()

    config = AgentRuntimeConfig.load()

    assert BaseAppConfig.resolve_base_dir() == tmp_path
    assert config.capabilities.summarization_trigger == 77


def test_runtime_env_config_parses_typed_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """Типизированный конфиг разбирает bool/float и хранит дефолты из одного источника."""
    defaults = RuntimeEnvConfig()
    assert defaults.api_token_recheck_seconds == SESSION_RECHECK_SECONDS
    assert defaults.session_cookie_secure is True
    assert defaults.version == 'dev'

    monkeypatch.setenv('SISYPHUS_SESSION_COOKIE_SECURE', '0')
    monkeypatch.setenv('SISYPHUS_API_TOKEN_RECHECK_SECONDS', '0.25')
    monkeypatch.setenv('SISYPHUS_PDF_FONT_PATH', '/fonts/font.ttf')
    monkeypatch.setenv('SISYPHUS_VERSION', '1.2.3')
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_USERNAME', 'admin')
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_PASSWORD', 'secret')
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_ROLE', 'user')
    clear_config_cache()

    config = RuntimeEnvConfig()

    assert config.session_cookie_secure is False
    assert config.api_token_recheck_seconds == 0.25
    assert config.pdf_font_path == '/fonts/font.ttf'
    assert config.version == '1.2.3'
    assert config.bootstrap_username == 'admin'
    assert config.bootstrap_password.get_secret_value() == 'secret'
    assert config.bootstrap_role == 'user'


def test_cookie_secure_reads_runtime_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """`cookie_secure()` берёт bool из типизированного поля, а не своего парсера."""
    monkeypatch.setenv('SISYPHUS_SESSION_COOKIE_SECURE', '0')
    clear_config_cache()
    assert cookie_secure() is False

    monkeypatch.setenv('SISYPHUS_SESSION_COOKIE_SECURE', '1')
    clear_config_cache()
    assert cookie_secure() is True


def test_env_loader_uses_direct_python_dotenv_import() -> None:
    """Загрузчик читает dotenv напрямую: optional-ветка `find_spec` удалена."""
    from pathlib import Path  # noqa: PLC0415 - локальный импорт

    from src.infrastructure.config import env as env_module  # noqa: PLC0415 - проверка исходника загрузчика

    source = Path(env_module.__file__).read_text(encoding='utf-8')
    assert 'find_spec' not in source
    assert 'from dotenv import dotenv_values' in source
