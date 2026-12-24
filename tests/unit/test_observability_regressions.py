"""Регрессии наблюдаемости: уровни и обязательные события P0/P1.

Каждый тест падает, если убрать соответствующий лог или вернуть прежний
уровень: события проверяются по JSON-записям, а не по факту вызова логгера.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest

from src.agent_core.agents.middlewares.degraded import mark_degraded, reset_degraded
from src.agent_core.mcp.run_context import run_credential_scope
from src.application.errors import ForbiddenError, SourceUnavailableError
from src.application.events import RunStatus, normalize_run_status
from src.application.identity.data_lifecycle import DeleteAccountUseCase
from src.bootstrap.tools.tool_envelope import fail_envelope
from src.infrastructure.http.url_guard import UrlGuard
from src.infrastructure.logging import clear_log_context, get_logger
from src.infrastructure.security.login_throttle import InMemoryLoginThrottle
from src.ui_reflex.chat.follower import RunFollower
from src.ui_reflex.runtime.body_limit import BodyLimitMiddleware
from src.ui_reflex.runtime.upload_guard import upload_body_limit_policy
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

if TYPE_CHECKING:
    from typing import ClassVar

    from starlette.types import Message, Receive, Scope, Send


def _records(buf: Any) -> list[dict[str, Any]]:
    return _parse_json_lines(buf)


def _find(records: list[dict[str, Any]], message: str) -> dict[str, Any]:
    for record in records:
        if record['message'] == message:
            return record
    raise AssertionError(f'событие {message!r} не найдено: {[item["message"] for item in records]}')


def test_normalize_run_status_without_status_is_failed_not_completed() -> None:
    """Потеря `status` в `run.terminal` не должна давать ложный `completed`."""
    # Arrange: лог-буфер для проверки контекста отказа.
    clear_log_context()
    buf, _ = _capture_json_logs()

    # Act: нормализация отсутствующего статуса запуска.
    status = normalize_run_status(None, run_id='run-1', conversation_id='conv-1')

    # Assert: `failed` вместо `completed`, причина и владелец в логе.
    assert status is RunStatus.FAILED
    record = _find(_records(buf), 'статус запуска отсутствует в терминальном событии')
    assert record['level'] == 'WARNING'
    assert record['run_id'] == 'run-1'
    assert record['conversation_id'] == 'conv-1'
    assert record['code'] == 'runtime_contract'


def test_normalize_run_status_of_unknown_value_logs_owner_and_raw() -> None:
    """Неизвестный непустой статус тоже `failed`, но с сырым значением и владельцем."""
    # Arrange: лог-буфер для проверки контекста отказа.
    clear_log_context()
    buf, _ = _capture_json_logs()

    # Act: нормализация незнакомого статуса запуска.
    status = normalize_run_status('paused', run_id='run-2', conversation_id='conv-2')

    # Assert: `failed` с сырым значением и владельцем запуска.
    assert status is RunStatus.FAILED
    record = _find(_records(buf), 'неизвестный статус запуска')
    assert record['level'] == 'WARNING'
    assert record['raw_status'] == 'paused'
    assert record['run_id'] == 'run-2'
    assert record['conversation_id'] == 'conv-2'
    assert record['code'] == 'runtime_contract'


def test_url_guard_denies_and_logs_ssrf_attempts() -> None:
    """SSRF-отказ — событие безопасности: WARNING с причиной и хостом."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    guard = UrlGuard()

    with pytest.raises(SourceUnavailableError):
        guard.validate('file:///etc/passwd')
    with pytest.raises(SourceUnavailableError):
        guard.validate('http://127.0.0.1/internal')

    records = [item for item in _records(buf) if item['message'].startswith('SSRF-гард')]
    assert records
    assert all(item['level'] == 'WARNING' for item in records)
    assert any(item.get('reason') == 'private_ip' for item in records)
    assert any(item.get('reason') == 'scheme' for item in records)


async def test_login_lockout_is_logged() -> None:
    """Блокировка перебора видна в логах без самого логина."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    throttle = InMemoryLoginThrottle(limit=2, window=timedelta(minutes=1), lockout=timedelta(minutes=1))

    await throttle.register_failure('candidate')
    await throttle.register_failure('candidate')

    record = _find(_records(buf), 'логин заблокирован после серии неудачных попыток')
    assert record['level'] == 'WARNING'
    assert 'candidate' not in str(record)


async def test_data_lifecycle_logs_acl_denial_and_partial_cleanup() -> None:
    """Отказ владельцу и сбой кэша после удаления видимы и не маскируются успехом."""
    clear_log_context()
    buf, _ = _capture_json_logs()

    class _AccountData:
        durable = True
        deleted: ClassVar[set[str]] = set()

        async def delete_user_data(self, *, user_id: str) -> None:
            self.deleted.add(user_id)

        async def is_user_deleted(self, *, user_id: str) -> bool:
            return user_id in self.deleted

    class _Ledger:
        async def append(self, *, user_id: str, deleted_at: object) -> None:
            del user_id, deleted_at

    class _RuntimeCache:
        def invalidate(self, user_id: str) -> None:
            del user_id
            raise RuntimeError('cache down')

    use_case = DeleteAccountUseCase(
        account_data=_AccountData(),
        ledger=_Ledger(),
        runtime_cache=_RuntimeCache(),
    )

    with pytest.raises(ForbiddenError):
        await use_case.execute(user_id='owner', actor_user_id='intruder')
    await use_case.execute(user_id='owner', actor_user_id='owner')

    records = _records(buf)
    assert _find(records, 'удаление аккаунта отклонено: действует не владелец')['level'] == 'WARNING'
    cache_failure = _find(records, 'кэш графов удалённого аккаунта не сброшен')
    assert cache_failure['level'] == 'ERROR'
    assert cache_failure['error_type'] == 'RuntimeError'
    assert _find(records, 'данные аккаунта удалены')['level'] == 'INFO'
    assert _AccountData.deleted == {'owner'}


async def test_degraded_reason_is_logged_once_with_root_cause() -> None:
    """Первая причина деградации — WARNING, повтор — только DEBUG."""
    clear_log_context()
    reset_degraded()
    buf, _ = _capture_json_logs()
    try:
        mark_degraded('stuck_loop')
        mark_degraded('budget_finalize')
    finally:
        reset_degraded()

    records = _records(buf)
    first = _find(records, 'запуск деградировал')
    assert first['level'] == 'WARNING'
    assert first['degraded_reason'] == 'stuck_loop'
    repeat = _find(records, 'повторная причина деградации проигнорирована')
    assert repeat['level'] == 'DEBUG'
    assert repeat['active_reason'] == 'stuck_loop'


def test_tool_envelope_logs_internal_failure() -> None:
    """`internal`/`unknown_outcome` инструмента важны для эксплуатации, а не только для модели."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    log = get_logger('test.tool_envelope')

    fail_envelope('internal', 'внутренняя ошибка')
    fail_envelope('unknown_outcome', 'исход неизвестен')
    fail_envelope('invalid_argument', 'неверный аргумент')

    records = _records(buf)
    internal = [item for item in records if item['message'] == 'инструмент вернул ошибку']
    assert len(internal) == 2
    assert {item['error_code'] for item in internal} == {'internal', 'unknown_outcome'}
    assert all(item['level'] == 'WARNING' for item in internal)
    debug = [item for item in records if item['message'] == 'инструмент вернул отказ']
    assert debug
    assert debug[0]['level'] == 'DEBUG'
    assert debug[0]['error_code'] == 'invalid_argument'
    assert log.name.startswith('sisyphus.')


async def test_tool_envelope_log_carries_tool_name_and_run_id() -> None:
    """Отказ инструмента сопоставим с tool и запуском: extra несёт `tool_name`/`run_id`."""
    # Arrange: отказ приходит из тела инструмента внутри исполнения запуска.
    clear_log_context()
    buf, _ = _capture_json_logs()

    def search_public_web() -> None:
        fail_envelope('internal', 'внутренняя ошибка')

    # Act
    with run_credential_scope('run-42'):
        search_public_web()

    # Assert: имя инструмента взято из кадра-вызывающего, run_id — из контекста.
    records = [item for item in _records(buf) if item['message'] == 'инструмент вернул ошибку']
    assert len(records) == 1
    assert records[0]['tool_name'] == 'search_public_web'
    assert records[0]['run_id'] == 'run-42'


async def test_follower_logs_session_revocation_reason() -> None:
    """Причина остановки polling должна быть в логе, а не только в notice."""
    clear_log_context()
    buf, _ = _capture_json_logs()

    class _Port:
        def client_alive(self) -> bool:
            return True

        async def session_alive(self) -> bool:
            return False

        async def expire_session(self) -> None:
            return None

        async def notice(self, text: str, kind: str = 'info') -> None:
            del text, kind

        async def clear_run_id(self, run_id: str, *, reason: str) -> None:
            del run_id, reason

        def clock(self) -> float:
            return 0.0

        async def sleep(self, seconds: float) -> None:
            del seconds

        async def connection(self, status: str, *, reason: str = '') -> None:
            del status, reason

    follower = RunFollower(
        port=_Port(),  # ty: ignore[invalid-argument-type]  # тестовый двойник _Port
        run_id='run-1',
        cursor=3,
        page_size=50,
        poll_interval=0.4,
        stall_seconds=60.0,
        timeout_seconds=1800.0,
        max_failures=5,
    )
    outcome = await follower.run()

    assert outcome.reason == 'session_revoked'
    record = _find(_records(buf), 'сопровождение остановлено: сессия отозвана')
    assert record['level'] == 'WARNING'
    assert record['run_id'] == 'run-1'


def test_logging_survives_unknown_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Неизвестный `APP_ENV` не должен ронять вызов лога из бизнес-кода."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    monkeypatch.setenv('APP_ENV', 'profile-test')
    log = get_logger('test.unknown_profile')

    log.info('сообщение при неизвестном профиле')

    record = _records(buf)[-1]
    assert record['message'] == 'сообщение при неизвестном профиле'
    assert record['env'] == 'unknown'


def test_masking_failure_is_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой маскирования заменяет запись маркером, а не выпускает PII."""
    clear_log_context()
    buf, _ = _capture_json_logs()

    import src.infrastructure.logging.logger as log_module  # noqa: PLC0415 - модуль патчится точечно

    def _boom(value: object) -> object:
        del value
        raise RuntimeError('masking rules broken')

    monkeypatch.setattr(log_module, 'mask_data', _boom)
    log = get_logger('test.masking.fail_closed')
    log.info('секретное сообщение', extra={'token': 'sk-secret', 'run_id': 'run-1'})

    record = _records(buf)[-1]
    assert record['message'] == '<MASKING_FAILED>'
    assert record['token'] == '<MASKING_FAILED>'  # noqa: S105 - проверка маскирования
    assert record['run_id'] == 'run-1'


async def test_upload_guard_ignores_non_numeric_content_length_with_debug_trace() -> None:
    """Нечисловой Content-Length не отклоняет загрузку, но оставляет след в DEBUG."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    forwarded: list[str] = []

    async def _app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        forwarded.append('called')

    async def _receive() -> Message:
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def _send(message: Message) -> None:
        del message

    middleware = BodyLimitMiddleware(_app, policies=(upload_body_limit_policy(),))
    scope: Scope = {'type': 'http', 'path': '/_upload', 'headers': [(b'content-length', b'12x')]}

    await middleware(scope, _receive, _send)

    record = _find(_records(buf), 'загрузка: Content-Length не число')
    assert record['level'] == 'DEBUG'
    assert record['stage'] == 'content_length'
    assert record['error_type'] == 'ValueError'
    assert forwarded == ['called']
