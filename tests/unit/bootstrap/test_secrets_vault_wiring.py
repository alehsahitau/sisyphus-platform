"""Bootstrap Secret Vault: поверхность контейнера и fail-closed KEK в production."""

from __future__ import annotations

import base64
import logging
from typing import TYPE_CHECKING, Any, cast

import pytest

from src.application.errors import SecretsVaultUnavailableError
from src.application.secrets.service import UserSecretsService
from src.bootstrap.entrypoints.worker import EXIT_UNAVAILABLE, run_worker
from src.infrastructure.config.secrets_vault import SecretsVaultConfig
from tests.support.container import build_test_container

if TYPE_CHECKING:
    from src.bootstrap.container import AppContainer

_KEK_ENVS = ('SISYPHUS_SECRETS_KEK_ACTIVE', 'SISYPHUS_SECRETS_KEK_V1')


@pytest.fixture(autouse=True)
def _without_kek(monkeypatch: pytest.MonkeyPatch) -> None:
    """Локальный env стенда не должен давать тестам валидный KEK случайно."""
    for name in _KEK_ENVS:
        monkeypatch.delenv(name, raising=False)


async def test_container_exposes_user_secrets_service() -> None:
    """Контейнер отдаёт прикладной сервис Secret Vault, а не репозиторий/шифр."""
    container = build_test_container()

    assert isinstance(container.user_secrets_service, UserSecretsService)
    await container.aclose()


async def test_local_and_test_start_without_kek_is_allowed() -> None:
    """В local/test отсутствие KEK не останавливает старт; операции дают ошибку."""
    container = build_test_container()
    container.secrets_vault_config = SecretsVaultConfig(require_kek_in_prod=True)

    handle = await container.ensure_runtime_ready(
        check_llm_provider=False,
        run_startup_maintenance=False,
    )

    assert handle is not None
    with pytest.raises(Exception, match='KEK'):
        await container.user_secrets_service.save_secret(
            'usr_no_kek',
            scope='user_mcp',
            binding_key='mcp.srv-1',
            value='token-value-long',
            allowed_hosts=('mcp.example.com',),
        )
    await container.aclose()


async def test_prod_without_kek_fails_closed_with_fatal_log(caplog: pytest.LogCaptureFixture) -> None:
    """В production валидный KEK обязателен: ensure_runtime_ready отказывает FATAL."""
    container = build_test_container()
    container.secrets_vault_config = SecretsVaultConfig(
        app_env='prod',
        require_kek_in_prod=True,
    )

    with caplog.at_level(logging.CRITICAL), pytest.raises(SecretsVaultUnavailableError) as exc_info:
        await container.ensure_runtime_ready(
            check_llm_provider=False,
            run_startup_maintenance=False,
        )

    assert exc_info.value.code == 'secrets_vault_unavailable'
    assert any(record.levelno == logging.CRITICAL for record in caplog.records)
    assert all('KEK' in record.getMessage() or record.levelno != logging.CRITICAL for record in caplog.records)
    await container.aclose()


async def test_prod_with_valid_kek_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """С валидным 32-байтным KEK production-проверка проходит."""
    monkeypatch.setenv('SISYPHUS_SECRETS_KEK_V1', base64.b64encode(b'k' * 32).decode('ascii'))
    container = build_test_container()
    container.secrets_vault_config = SecretsVaultConfig(
        app_env='prod',
        require_kek_in_prod=True,
    )
    handle = await container.ensure_runtime_ready(
        check_llm_provider=False,
        run_startup_maintenance=False,
    )
    assert handle is not None
    await container.aclose()


async def test_worker_entrypoint_returns_unavailable_when_vault_not_ready(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка KEK в production даёт EXIT_UNAVAILABLE и закрывает контейнер."""

    class _Container:
        def __init__(self) -> None:
            self.closed = False

        async def ensure_runtime_ready(self, **_kwargs: Any) -> Any:
            raise SecretsVaultUnavailableError('нет KEK')

        async def aclose(self) -> None:
            self.closed = True

    container = _Container()
    with caplog.at_level(logging.CRITICAL):
        code = await run_worker(cast('AppContainer', container))

    assert code == EXIT_UNAVAILABLE
    assert container.closed is True
    assert any(record.levelno == logging.CRITICAL for record in caplog.records)
