"""Отказы провайдера модели: понятная причина вместо «внутренней ошибки»."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from src.agent_core.models import (
    ChatModelError,
    ProviderConfigError,
    ProviderNotInstalledError,
    UnknownProviderError,
)
from src.application.errors import InternalApplicationError, ProviderUnavailableError
from src.infrastructure.agent_runtime.stream_helpers import PROVIDER_UNAVAILABLE_REASONS, _translate_runtime_error


class _ProviderError(Exception):
    """Исключение HTTP-клиента провайдера: у него есть статус ответа."""

    def __init__(self, status_code: int, *, retry_after: object = None, headers: dict[str, str] | None = None) -> None:
        super().__init__('provider said no')
        self.status_code = status_code
        if retry_after is not None:
            self.retry_after = retry_after
        if headers is not None:
            self.response = SimpleNamespace(headers=headers)


class APIConnectionError(Exception):
    """Транспортный отказ без HTTP-статуса (имя важно для классификации)."""


class APITimeoutError(Exception):
    """Транспортный таймаут без HTTP-статуса (имя важно для классификации)."""


@pytest.mark.parametrize(
    ('status', 'fragment', 'reason'),
    [
        (400, 'параметры', 'bad_request'),
        (401, 'ключ', 'invalid_key'),
        (403, 'права', 'forbidden'),
        (404, 'base_url', 'model_or_url_not_found'),
        (408, 'вовремя', 'timeout'),
        (413, 'сократите контекст', 'request_too_large'),
        (422, 'параметры', 'bad_request'),
        (429, 'частоту', 'rate_limited'),
        (500, 'Повторите', 'server_error'),
        (503, 'Повторите', 'server_error'),
    ],
)
def test_provider_status_is_reported_as_unavailable(status: int, fragment: str, reason: str) -> None:
    """HTTP-ответ провайдера не маскируется под сбой кода и несёт машинную причину."""
    error = _translate_runtime_error(_ProviderError(status))

    assert isinstance(error, ProviderUnavailableError)
    assert fragment in error.message
    assert error.details['reason'] == reason
    assert reason in PROVIDER_UNAVAILABLE_REASONS


@pytest.mark.parametrize('error_type', [APIConnectionError, APITimeoutError])
def test_connection_error_names_address_and_network(error_type: type[Exception]) -> None:
    """Транспортный отказ объясняет адрес и сеть, а не «внутреннюю ошибку»."""
    error = _translate_runtime_error(error_type('boom'))

    assert isinstance(error, ProviderUnavailableError)
    assert 'сеть' in error.message
    assert error.details['reason'] == 'connection_failed'


@pytest.mark.parametrize(
    'exc',
    [
        ProviderConfigError('dialect bad'),
        ProviderNotInstalledError('langchain-secret', 'secret'),
        UnknownProviderError('secret-name', ('ollama',)),
    ],
)
def test_provider_config_errors_are_neutral_and_do_not_ask_to_retry(exc: Exception) -> None:
    """Ошибка настройки модели — `config_error`, а не «повторите позже»."""
    error = _translate_runtime_error(exc)

    assert isinstance(error, ProviderUnavailableError)
    assert error.details['reason'] == 'config_error'
    assert 'настроен неверно' in error.message
    assert 'Повторите' not in error.message
    assert 'secret' not in error.message


def test_generic_chat_model_error_keeps_generic_message_with_reason() -> None:
    """Неклассифицированный `ChatModelError` остаётся `provider_unavailable` с причиной."""
    error = _translate_runtime_error(ChatModelError('down'))

    assert isinstance(error, ProviderUnavailableError)
    assert error.details['reason'] == 'provider_error'


@pytest.mark.parametrize(
    ('kwargs', 'expected'),
    [
        ({'retry_after': 17}, 17),
        ({'retry_after': '12.0'}, 12),
        ({'headers': {'Retry-After': '30'}}, 30),
        ({'headers': {'retry-after': 'bad'}}, None),
    ],
)
def test_rate_limit_preserves_retry_after_seconds(kwargs: dict[str, Any], expected: int | None) -> None:
    """`Retry-After` из атрибута или заголовка становится целым числом в details."""
    error = _translate_runtime_error(_ProviderError(429, **kwargs))

    assert error.details.get('retry_after_seconds') == expected


def test_provider_reason_merges_existing_details_without_mutation() -> None:
    """Причина добавляется к диагностике, исходный словарь не меняется."""
    original = {'recursion_limit': 25}

    error = _translate_runtime_error(_ProviderError(503), details=original)

    assert error.details == {'recursion_limit': 25, 'reason': 'server_error'}
    assert original == {'recursion_limit': 25}


def test_unmapped_provider_status_stays_internal() -> None:
    """Неизвестный статус не выдумывает причину и остаётся внутренним сбоем."""
    error = _translate_runtime_error(_ProviderError(418))

    assert isinstance(error, InternalApplicationError)


def test_unrelated_exception_stays_internal() -> None:
    """Обычное исключение остаётся внутренней ошибкой без деталей."""
    error = _translate_runtime_error(ValueError('secret detail'))

    assert isinstance(error, InternalApplicationError)
    assert 'secret' not in error.message
