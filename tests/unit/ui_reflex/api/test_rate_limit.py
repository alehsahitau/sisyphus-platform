# mypy: disable-error-code="no-untyped-def,arg-type"
"""Per-user rate-limit `/api/v1`: 429 с `Retry-After` и границы лимитера."""

from __future__ import annotations

from types import SimpleNamespace

from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines
from tests.unit.ui_reflex.api.conftest import auth_service

from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus
from src.infrastructure.config.api import ApiRateLimitSection, ApiSettings
from src.ui_reflex.api.rate_limit import InMemoryApiRateLimiter

_TOKEN_1 = 'sid-token-' + 'a' * 32
_TOKEN_2 = 'sid-token-' + 'b' * 32


def _principal(user_id: str) -> AuthenticatedSessionDTO:
    return AuthenticatedSessionDTO(
        user_id=user_id,
        username=user_id,
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
    )


class _PerTokenAuth:
    """Сервис сессий, различающий owner по токену."""

    async def resolve(self, token: str) -> AuthenticatedSessionDTO | None:
        return _principal('u-1') if token == _TOKEN_1 else _principal('u-2')


class _Clock:
    """Управляемые монотонные часы."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _settings(*, requests: int = 2, enabled: bool = True) -> ApiSettings:
    return ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=enabled, requests=requests, window_seconds=60.0))


def _headers(token: str) -> dict[str, str]:
    return {
        'origin': 'https://app.example',
        'x-sisyphus-csrf': '1',
        'cookie': f'__Host-sisyphus_sid={token}',
    }


def _container(principal) -> SimpleNamespace:
    return SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(principal)))


async def test_requests_under_limit_pass(make_client, principal) -> None:
    """Запросы в пределах лимита проходят."""
    async with make_client(_container(principal), settings=_settings()) as client:
        first = await client.get('/me', headers=_headers(_TOKEN_1))
        second = await client.get('/me', headers=_headers(_TOKEN_1))

    assert first.status_code == 200
    assert second.status_code == 200


async def test_exceeding_budget_returns_429_with_retry_after(make_client) -> None:
    """Третий запрос при лимите 2 — 429 с `retry_after_seconds` и `Retry-After`."""
    async with make_client(
        SimpleNamespace(auth_service=SimpleNamespace(resolve=_PerTokenAuth().resolve)),
        settings=_settings(),
    ) as client:
        await client.get('/me', headers=_headers(_TOKEN_1))
        await client.get('/me', headers=_headers(_TOKEN_1))
        response = await client.get('/me', headers=_headers(_TOKEN_1))

    assert response.status_code == 429
    body = response.json()
    assert body['code'] == 'too_many_attempts'
    assert body['retry_after_seconds'] >= 1
    assert response.headers['retry-after'] == str(body['retry_after_seconds'])


async def test_limit_is_per_principal(make_client) -> None:
    """Лимит считается по principal, а не глобально."""
    async with make_client(
        SimpleNamespace(auth_service=SimpleNamespace(resolve=_PerTokenAuth().resolve)),
        settings=_settings(),
    ) as client:
        await client.get('/me', headers=_headers(_TOKEN_1))
        await client.get('/me', headers=_headers(_TOKEN_1))
        other = await client.get('/me', headers=_headers(_TOKEN_2))

    assert other.status_code == 200


def test_window_slides_and_next_refusal_uses_fresh_window() -> None:
    """Окно фиксированное: после его окончания счётчик начинается заново."""
    clock = _Clock()
    limiter = InMemoryApiRateLimiter(requests=2, window_seconds=60.0, clock=clock)

    assert limiter.check('u-1') is None
    assert limiter.check('u-1') is None
    assert limiter.check('u-1') is not None

    clock.now = 61.0
    assert limiter.check('u-1') is None


def test_limiter_is_bounded() -> None:
    """Словарь лимитера не растёт больше `max_tracked_users`."""
    clock = _Clock()
    limiter = InMemoryApiRateLimiter(requests=10, window_seconds=60.0, clock=clock, max_tracked_users=2)

    for index in range(5):
        clock.now = float(index)
        limiter.check(f'u-{index}')

    assert limiter.tracked_users <= 2


async def test_exceeding_budget_logs_warning_with_code(make_client) -> None:
    """Отказ лимита пишется WARNING с `code` и `user_id` (без PII)."""
    buf, _ = _capture_json_logs()
    async with make_client(
        SimpleNamespace(auth_service=SimpleNamespace(resolve=_PerTokenAuth().resolve)),
        settings=_settings(requests=1),
    ) as client:
        await client.get('/me', headers=_headers(_TOKEN_1))
        await client.get('/me', headers=_headers(_TOKEN_1))

    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: лимит запросов']

    assert records
    assert records[0]['level'] == 'WARNING'
    assert records[0]['code'] == 'too_many_attempts'
    assert records[0]['user_id'] == 'u-1'
