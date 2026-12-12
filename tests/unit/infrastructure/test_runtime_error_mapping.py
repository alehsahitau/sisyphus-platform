"""Отказы провайдера модели: понятная причина вместо «внутренней ошибки»."""

from __future__ import annotations

import pytest

from src.application.errors import InternalApplicationError, ProviderUnavailableError
from src.infrastructure.agent_runtime.stream_helpers import _translate_runtime_error


class _ProviderError(Exception):
    """Исключение HTTP-клиента провайдера: у него есть статус ответа."""

    def __init__(self, status_code: int) -> None:
        super().__init__('provider said no')
        self.status_code = status_code


class APIConnectionError(Exception):
    """Транспортный отказ без HTTP-статуса (имя важно для классификации)."""


@pytest.mark.parametrize(
    ('status', 'fragment'),
    [
        (401, 'ключ'),
        (403, 'права'),
        (404, 'base_url'),
        (429, 'частоту'),
        (503, 'Повторите'),
    ],
)
def test_provider_status_is_reported_as_unavailable(status: int, fragment: str) -> None:
    """HTTP-ответ провайдера не маскируется под сбой кода."""
    error = _translate_runtime_error(_ProviderError(status))

    assert isinstance(error, ProviderUnavailableError)
    assert fragment in error.message


def test_connection_error_names_address_and_network() -> None:
    """Транспортный отказ объясняет адрес и сеть, а не «внутреннюю ошибку»."""
    error = _translate_runtime_error(APIConnectionError('boom'))

    assert isinstance(error, ProviderUnavailableError)
    assert 'сеть' in error.message


def test_unrelated_exception_stays_internal() -> None:
    """Обычное исключение остаётся внутренней ошибкой без деталей."""
    error = _translate_runtime_error(ValueError('secret detail'))

    assert isinstance(error, InternalApplicationError)
    assert 'secret' not in error.message
