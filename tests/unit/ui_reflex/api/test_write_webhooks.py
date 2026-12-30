"""HTTP-граница `POST /api/v1/webhooks/triggers/{trigger_id}` (Job E2).

Проверяет реальную ASGI-композицию `ApiTokenAuthMiddleware` + `Mount('/api/v1')`
+ `build_api_app` с Bearer-токеном и cookie-сессией, запрет произвольного
промпта/переопределений, per-user rate-limit, суточную квоту, паузу,
ownership A/B и сквозное подавление дубликатов по `event_id`.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.routing import Mount
from tests.support.storage import InMemoryApiTokenRepository, InMemoryUserRepository
from tests.unit.application.test_user_triggers import FakeAcceptTurn, FakeTriggerRepository

from src.application.errors import BusyError, InvalidCommandError
from src.application.identity.api_tokens import ApiTokenAuthService, CreateApiTokenUseCase
from src.application.shared.dto import AuthenticatedSessionDTO
from src.application.triggers import FireTriggerWebhookUseCase, TriggerDispatcher, webhook_trigger_run_id
from src.domain.trigger import TriggerKind, TriggerRun, TriggerRunStatus, TriggerScheduleType, UserTrigger
from src.domain.value_objects import OnboardingStatus
from src.infrastructure.config.api import ApiRateLimitSection, ApiSettings
from src.infrastructure.security.login_throttle import InMemoryLoginThrottle
from src.ui_reflex.api.router import build_api_app
from src.ui_reflex.auth.bearer import ApiTokenAuthMiddleware, reset_api_token_checks

_OWNER = 'u-owner'
_STRANGER = 'u-stranger'
_COOKIE = 'sid-token-' + 'w' * 32
_NOW = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)

_COOKIE_HEADERS = {
    'origin': 'https://app.example',
    'x-sisyphus-csrf': '1',
    'cookie': f'__Host-sisyphus_sid={_COOKIE}',
}


@pytest.fixture(autouse=True)
def _clean_bearer_cache() -> None:
    """Сбросить модульный кэш проверки Bearer-токенов между тестами."""
    reset_api_token_checks()


def _eligible_trigger(
    *,
    trigger_id: str = 'trg_wh_1',
    user_id: str = _OWNER,
    kind: TriggerKind = TriggerKind.AGENT_PROMPT,
    enabled: bool = True,
    webhook_enabled: bool = True,
    max_runs_per_day: int = 4,
) -> UserTrigger:
    """Собрать триггер для HTTP-сценариев webhook."""
    payload: dict[str, Any] = (
        {
            'agent_id': 'assistant',
            'prompt_template': 'Проверить статус задач на {date} ({trigger_name})',
            'attached_skill_slugs': ['structured-plan'],
            'conversation_mode': 'dedicated',
            **({'webhook_enabled': True} if webhook_enabled else {}),
        }
        if kind is TriggerKind.AGENT_PROMPT
        else {}
    )
    return UserTrigger(
        trigger_id=trigger_id,
        user_id=user_id,
        name='Job Watch',
        kind=kind,
        schedule_type=TriggerScheduleType.CRON,
        cron_expr='0 9 * * *',
        timezone='UTC',
        payload=payload,
        enabled=enabled,
        max_runs_per_day=max_runs_per_day,
        next_fire_at=_NOW + timedelta(hours=6),
        created_at=_NOW - timedelta(days=1),
        updated_at=_NOW - timedelta(days=1),
    )


class _WebhookStack:
    """Полный HTTP-стек `/api/v1/webhooks/triggers/{trigger_id}` на тестовых двойниках."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        rate_limit: ApiRateLimitSection | None = None,
        webhook_enabled_in_container: bool = True,
    ) -> None:
        self.users = InMemoryUserRepository()
        self.users.register_user(user_id=_OWNER, username='owner', password='secret-owner')  # noqa: S106 - тестовый пароль
        self.users.register_user(user_id=_STRANGER, username='stranger', password='secret-stranger')  # noqa: S106 - тестовый пароль
        self.tokens = InMemoryApiTokenRepository()
        self.throttle = InMemoryLoginThrottle()
        self.token_auth = ApiTokenAuthService(users=self.users, tokens=self.tokens, throttle=self.throttle)
        self.create_token = CreateApiTokenUseCase(tokens=self.tokens)

        self.repository = FakeTriggerRepository()
        self.accept = FakeAcceptTurn()
        self.dispatcher = TriggerDispatcher(accept_turn=cast('Any', self.accept))
        self.use_case = (
            FireTriggerWebhookUseCase(
                repository=cast('Any', self.repository),
                dispatcher=self.dispatcher,
                clock=lambda: _NOW,
            )
            if webhook_enabled_in_container
            else None
        )

        async def _resolve_cookie(token: str) -> AuthenticatedSessionDTO | None:
            if token != _COOKIE:
                return None
            return AuthenticatedSessionDTO(
                user_id=_OWNER,
                username='owner',
                role='user',
                onboarding_status=OnboardingStatus.ONBOARDED,
                locale='ru',
                palette=None,
            )

        self.container = SimpleNamespace(
            api_token_auth_service=self.token_auth,
            auth_service=SimpleNamespace(resolve=_resolve_cookie),
            fire_trigger_webhook_use_case=self.use_case,
        )
        for target in (
            'src.ui_reflex.auth.bearer.get_app_container',
            'src.ui_reflex.api.auth.get_app_container',
            'src.ui_reflex.api.writes.common.get_app_container',
        ):
            monkeypatch.setattr(target, lambda: self.container)

        settings = ApiSettings.load(rate_limit=rate_limit or ApiRateLimitSection(enabled=False))
        inner = build_api_app(settings)
        self.app = Starlette(routes=[Mount('/api/v1', app=inner)])
        self.app.add_middleware(ApiTokenAuthMiddleware)

    def client(self) -> AsyncClient:
        """Создать ASGI-клиент для смонтированного `/api/v1`."""
        return AsyncClient(transport=ASGITransport(app=self.app), base_url='https://app.example')

    async def issue_bearer(self, user_id: str, name: str = 'webhook-caller') -> str:
        """Выпустить реальный CLI/API Bearer-токен для пользователя."""
        issued = await self.create_token.execute(user_id=user_id, name=name)
        return issued.token


async def test_webhook_bearer_auth_executes_and_suppresses_duplicates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bearer-токен владельца запускает разрешённый триггер; повторный `event_id` подавляется."""
    stack = _WebhookStack(monkeypatch)
    stack.repository.triggers['trg_wh_1'] = _eligible_trigger(max_runs_per_day=1)
    token = await stack.issue_bearer(_OWNER)
    headers = {'Authorization': f'Bearer {token}', 'Idempotency-Key': 'evt-2026-04-15-01'}

    async with stack.client() as client:
        first = await client.post('/api/v1/webhooks/triggers/trg_wh_1', headers=headers)
        second = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1',
            headers={'Authorization': f'Bearer {token}'},
            json={'event_id': 'evt-2026-04-15-01'},
        )

    assert first.status_code == 202
    assert first.headers['cache-control'] == 'no-store'
    first_body = first.json()
    assert first_body['ok'] is True
    assert first_body['duplicate'] is False
    assert first_body['status'] == 'started'
    assert first_body['run_id'] == 'run-1'
    assert first_body['trigger_id'] == 'trg_wh_1'
    assert first_body['event_id'] == 'evt-2026-04-15-01'

    assert second.status_code == 200
    second_body = second.json()
    assert second_body['ok'] is True
    assert second_body['duplicate'] is True
    assert second_body['run_id'] == 'run-1'
    assert second_body['trigger_run_id'] == first_body['trigger_run_id']

    # AcceptTurnUseCase вызван ровно один раз сохранённым шаблоном владельца, без новых секретов.
    assert len(stack.accept.commands) == 1
    cmd = stack.accept.commands[0]
    assert cmd.user_id == _OWNER
    assert cmd.user_role == 'user'
    assert cmd.execution_class == 'scheduled'
    assert cmd.modes == {'agent': 'assistant'}
    assert cmd.prompt == 'Проверить статус задач на 2026-04-15 (Job Watch)\n\nAttached skills: structured-plan'


async def test_webhook_cookie_session_with_csrf_works_and_without_csrf_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cookie-сессия владельца требует CSRF; с валидным CSRF запрос принимается."""
    stack = _WebhookStack(monkeypatch)
    stack.repository.triggers['trg_wh_1'] = _eligible_trigger()

    async with stack.client() as client:
        no_csrf = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1',
            headers={'origin': 'https://app.example', 'cookie': f'__Host-sisyphus_sid={_COOKIE}'},
            json={'event_id': 'evt-cookie-1'},
        )
        ok = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1',
            headers=_COOKIE_HEADERS,
            json={'event_id': 'evt-cookie-1'},
        )

    assert no_csrf.status_code == 403
    assert no_csrf.json()['code'] == 'csrf_rejected'
    assert ok.status_code == 202
    assert ok.json()['run_id'] == 'run-1'


async def test_webhook_rejects_anonymous_and_invalid_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Анонимный запрос без CSRF — 403; без сессии с CSRF и с неверным Bearer — `401 unauthenticated`."""
    stack = _WebhookStack(monkeypatch)
    stack.repository.triggers['trg_wh_1'] = _eligible_trigger()

    async with stack.client() as client:
        anon_no_csrf = await client.post('/api/v1/webhooks/triggers/trg_wh_1', json={'event_id': 'evt-1'})
        anon_with_csrf = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1',
            headers={'origin': 'https://app.example', 'x-sisyphus-csrf': '1'},
            json={'event_id': 'evt-1'},
        )
        bad_bearer = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1',
            headers={'Authorization': 'Bearer ' + 'z' * 40},
            json={'event_id': 'evt-1'},
        )

    assert anon_no_csrf.status_code == 403
    assert anon_no_csrf.json()['code'] == 'csrf_rejected'
    assert anon_with_csrf.status_code == 401
    assert anon_with_csrf.json()['code'] == 'unauthenticated'
    assert bad_bearer.status_code == 401
    assert bad_bearer.json()['code'] == 'unauthenticated'
    assert stack.accept.commands == []


@pytest.mark.parametrize(
    'forbidden_body',
    [
        {'event_id': 'evt-1', 'prompt': 'rm -rf /'},
        {'event_id': 'evt-1', 'prompt_template': 'override'},
        {'event_id': 'evt-1', 'text': 'arbitrary prompt'},
        {'event_id': 'evt-1', 'agent': 'admin_agent'},
        {'event_id': 'evt-1', 'agent_id': 'other_agent'},
        {'event_id': 'evt-1', 'model': 'gpt-5'},
        {'event_id': 'evt-1', 'command': '/shell'},
        {'event_id': 'evt-1', 'user_id': _STRANGER},
        {'event_id': 'evt-1', 'thread_id': 'conv-other'},
        {'event_id': 'evt-1', 'conversation_id': 'conv-other'},
        {'event_id': 'evt-1', 'max_runs_per_day': 96},
        {'event_id': 'evt-1', 'shell': 'echo pwned'},
    ],
)
async def test_webhook_rejects_arbitrary_prompt_and_untrusted_overrides(
    monkeypatch: pytest.MonkeyPatch,
    forbidden_body: dict[str, Any],
) -> None:
    """Любой произвольный промпт или переопределение в теле отклоняются `422 invalid_command`."""
    stack = _WebhookStack(monkeypatch)
    stack.repository.triggers['trg_wh_1'] = _eligible_trigger()
    token = await stack.issue_bearer(_OWNER)

    async with stack.client() as client:
        response = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1',
            headers={'Authorization': f'Bearer {token}'},
            json=forbidden_body,
        )

    assert response.status_code == 422
    assert response.json()['code'] == 'invalid_command'
    assert response.json()['params']['reason'] == 'unsupported_field'
    assert stack.accept.commands == []


async def test_webhook_validates_event_id_presence_format_and_header_body_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отсутствующий/кривой `event_id` — 400; расхождение заголовка и тела — 422."""
    stack = _WebhookStack(monkeypatch)
    stack.repository.triggers['trg_wh_1'] = _eligible_trigger()
    token = await stack.issue_bearer(_OWNER)
    auth = {'Authorization': f'Bearer {token}'}

    async with stack.client() as client:
        missing = await client.post('/api/v1/webhooks/triggers/trg_wh_1', headers=auth, json={})
        bad_chars = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1', headers=auth, json={'event_id': 'bad event id!'}
        )
        non_str = await client.post('/api/v1/webhooks/triggers/trg_wh_1', headers=auth, json={'event_id': 123})
        mismatch = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1',
            headers={**auth, 'Idempotency-Key': 'evt-header'},
            json={'event_id': 'evt-body'},
        )
        matching = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1',
            headers={**auth, 'Idempotency-Key': 'evt-same'},
            json={'event_id': 'evt-same'},
        )

    assert missing.status_code == 400
    assert missing.json()['code'] == 'missing_idempotency_key'
    assert bad_chars.status_code == 400
    assert bad_chars.json()['code'] == 'invalid_idempotency_key'
    assert non_str.status_code == 422
    assert non_str.json()['code'] == 'invalid_command'
    assert mismatch.status_code == 422
    assert mismatch.json()['code'] == 'invalid_command'
    assert matching.status_code == 202
    assert matching.json()['event_id'] == 'evt-same'


async def test_webhook_enforces_ownership_eligibility_pause_and_daily_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Чужой триггер — 404; без opt-in/не тот вид/пауза — 422; квота — 429."""
    stack = _WebhookStack(monkeypatch)
    stack.repository.triggers['trg_ok'] = _eligible_trigger(trigger_id='trg_ok', max_runs_per_day=1)
    stack.repository.triggers['trg_no_opt_in'] = _eligible_trigger(trigger_id='trg_no_opt_in', webhook_enabled=False)
    stack.repository.triggers['trg_memory'] = _eligible_trigger(
        trigger_id='trg_memory', kind=TriggerKind.MEMORY_CURATION, webhook_enabled=False
    )
    stack.repository.triggers['trg_paused'] = _eligible_trigger(trigger_id='trg_paused', enabled=False)

    owner_token = await stack.issue_bearer(_OWNER)
    stranger_token = await stack.issue_bearer(_STRANGER)

    async with stack.client() as client:
        foreign = await client.post(
            '/api/v1/webhooks/triggers/trg_ok',
            headers={'Authorization': f'Bearer {stranger_token}'},
            json={'event_id': 'evt-foreign'},
        )
        missing = await client.post(
            '/api/v1/webhooks/triggers/trg_unknown',
            headers={'Authorization': f'Bearer {owner_token}'},
            json={'event_id': 'evt-missing'},
        )
        no_opt_in = await client.post(
            '/api/v1/webhooks/triggers/trg_no_opt_in',
            headers={'Authorization': f'Bearer {owner_token}'},
            json={'event_id': 'evt-no-opt-in'},
        )
        wrong_kind = await client.post(
            '/api/v1/webhooks/triggers/trg_memory',
            headers={'Authorization': f'Bearer {owner_token}'},
            json={'event_id': 'evt-memory'},
        )
        paused = await client.post(
            '/api/v1/webhooks/triggers/trg_paused',
            headers={'Authorization': f'Bearer {owner_token}'},
            json={'event_id': 'evt-paused'},
        )
        first = await client.post(
            '/api/v1/webhooks/triggers/trg_ok',
            headers={'Authorization': f'Bearer {owner_token}'},
            json={'event_id': 'evt-quota-1'},
        )
        over_budget = await client.post(
            '/api/v1/webhooks/triggers/trg_ok',
            headers={'Authorization': f'Bearer {owner_token}'},
            json={'event_id': 'evt-quota-2'},
        )

    assert foreign.status_code == 404
    assert foreign.json()['code'] == 'not_found'
    assert missing.status_code == 404
    assert missing.json()['code'] == 'not_found'
    assert no_opt_in.status_code == 422
    assert wrong_kind.status_code == 422
    assert paused.status_code == 422
    assert first.status_code == 202
    assert over_budget.status_code == 429
    assert over_budget.json()['code'] == 'too_many_attempts'
    assert len(stack.accept.commands) == 1


async def test_webhook_enforces_api_rate_limit_and_unavailable_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    """Общий per-user rate-limit `/api/v1` возвращает `429`; без use case — `503 api_unavailable`."""
    limited = _WebhookStack(
        monkeypatch,
        rate_limit=ApiRateLimitSection(enabled=True, requests=1, window_seconds=60.0),
    )
    limited.repository.triggers['trg_wh_1'] = _eligible_trigger(max_runs_per_day=10)
    token = await limited.issue_bearer(_OWNER)
    headers = {'Authorization': f'Bearer {token}'}

    async with limited.client() as client:
        first = await client.post('/api/v1/webhooks/triggers/trg_wh_1', headers=headers, json={'event_id': 'evt-rl-1'})
        second = await client.post('/api/v1/webhooks/triggers/trg_wh_1', headers=headers, json={'event_id': 'evt-rl-2'})

    assert first.status_code == 202
    assert second.status_code == 429
    assert second.json()['code'] == 'too_many_attempts'
    assert int(second.headers['retry-after']) >= 1

    unavailable = _WebhookStack(monkeypatch, webhook_enabled_in_container=False)
    token_unavail = await unavailable.issue_bearer(_OWNER)
    async with unavailable.client() as client:
        resp = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1',
            headers={'Authorization': f'Bearer {token_unavail}'},
            json={'event_id': 'evt-unavail'},
        )
    assert resp.status_code == 503
    assert resp.json()['code'] == 'api_unavailable'


async def test_webhook_http_status_contract_for_deferred_transient_permanent_and_in_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`deferred` -> 409 busy (с повтором), `dispatch_failed` -> 503 (с повтором), постоянная ошибка -> 422, in-flight -> 409."""
    stack = _WebhookStack(monkeypatch)
    stack.repository.triggers['trg_wh_1'] = _eligible_trigger(max_runs_per_day=5)
    token = await stack.issue_bearer(_OWNER)
    headers = {'Authorization': f'Bearer {token}'}

    async with stack.client() as client:
        # 1. BusyError -> 409 busy; повтор с тем же event_id -> 202, затем 200 duplicate.
        stack.accept.fail = BusyError('busy')
        deferred = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1', headers=headers, json={'event_id': 'evt-busy'}
        )
        stack.accept.fail = None
        recovered = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1', headers=headers, json={'event_id': 'evt-busy'}
        )
        dup = await client.post('/api/v1/webhooks/triggers/trg_wh_1', headers=headers, json={'event_id': 'evt-busy'})

        # 2. Временный dispatch_failed -> 503 api_unavailable; повтор тем же event_id -> 202.
        stack.accept.fail = RuntimeError('transient outage')
        transient = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1', headers=headers, json={'event_id': 'evt-transient'}
        )
        stack.accept.fail = None
        transient_ok = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1', headers=headers, json={'event_id': 'evt-transient'}
        )

        # 3. Постоянная ошибка приёма -> 422 invalid_command.
        stack.accept.fail = InvalidCommandError('bad agent')
        permanent = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1', headers=headers, json={'event_id': 'evt-perm'}
        )

        # 4. Параллельная незавершённая аренда того же event_id -> 409 operation_in_progress.
        stack.repository.runs.append(
            TriggerRun(
                trigger_run_id=webhook_trigger_run_id('trg_wh_1', 'evt-inflight'),
                trigger_id='trg_wh_1',
                user_id=_OWNER,
                scheduled_for=_NOW,
                run_id=None,
                status=TriggerRunStatus.STARTED,
                error_code='dispatch_in_progress',
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
        in_flight = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1', headers=headers, json={'event_id': 'evt-inflight'}
        )

    assert deferred.status_code == 409
    assert deferred.json()['code'] == 'busy'
    assert recovered.status_code == 202
    assert recovered.json()['duplicate'] is False
    assert recovered.json()['run_id'] == 'run-1'
    assert dup.status_code == 200
    assert dup.json()['duplicate'] is True
    assert dup.json()['run_id'] == 'run-1'

    assert transient.status_code == 503
    assert transient.json()['code'] == 'api_unavailable'
    assert transient_ok.status_code == 202
    assert transient_ok.json()['run_id'] == 'run-2'

    assert permanent.status_code == 422
    assert permanent.json()['code'] == 'invalid_command'

    assert in_flight.status_code == 409
    assert in_flight.json()['code'] == 'operation_in_progress'


async def test_webhook_duplicate_of_accepted_then_failed_run_returns_200_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Повтор уже принятого события, чей run позже завершился `failed`/`cancelled`, возвращает `200 duplicate`."""
    stack = _WebhookStack(monkeypatch)
    stack.repository.triggers['trg_wh_1'] = _eligible_trigger()
    token = await stack.issue_bearer(_OWNER)
    headers = {'Authorization': f'Bearer {token}'}

    async with stack.client() as client:
        accepted = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1',
            headers=headers,
            json={'event_id': 'evt-failed-later'},
        )
        assert accepted.status_code == 202
        accepted_run_id = accepted.json()['run_id']

        # Имитируем `_sync_terminal`: run упал/отменён уже после приёма (run_id сохранён).
        stack.repository.runs[0] = replace(
            stack.repository.runs[0],
            status=TriggerRunStatus.FAILED,
            error_code='cancelled',
        )

        replay = await client.post(
            '/api/v1/webhooks/triggers/trg_wh_1',
            headers=headers,
            json={'event_id': 'evt-failed-later'},
        )

    assert replay.status_code == 200
    body = replay.json()
    assert body['ok'] is True
    assert body['duplicate'] is True
    assert body['status'] == TriggerRunStatus.FAILED.value
    assert body['run_id'] == accepted_run_id
    assert len(stack.accept.commands) == 1
