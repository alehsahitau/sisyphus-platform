"""Политика публичной регистрации: безопасный production-default."""

from __future__ import annotations

from src.infrastructure.config.app_config import Environment
from src.infrastructure.config.registration import registration_enabled


def test_local_and_test_enable_registration_by_default() -> None:
    """На стендах регистрация включена, пока флаг явно не выключен."""
    assert registration_enabled({}, Environment.LOCAL) is True
    assert registration_enabled({}, Environment.TEST) is True
    assert registration_enabled({'SISYPHUS_REGISTRATION_ENABLED': '0'}, Environment.LOCAL) is False


def test_prod_requires_two_flags() -> None:
    """В prod одного `ENABLED=1` недостаточно: нужен `ALLOW_PUBLIC=1`."""
    assert registration_enabled({}, Environment.PROD) is False
    assert registration_enabled({'SISYPHUS_REGISTRATION_ENABLED': '1'}, Environment.PROD) is False
    assert (
        registration_enabled(
            {
                'SISYPHUS_REGISTRATION_ENABLED': '1',
                'SISYPHUS_REGISTRATION_ALLOW_PUBLIC': '1',
            },
            Environment.PROD,
        )
        is True
    )
