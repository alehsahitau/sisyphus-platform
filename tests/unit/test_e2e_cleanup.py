"""Unit-тесты очистки E2E-данных: одна транзакция и только E2E-пользователь."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pytest


def test_cleanup_database_is_single_transaction_for_e2e_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """Очистка удаляет данные E2E-пользователя одной транзакцией."""
    from tests.e2e import test_reflex_worker_acceptance as e2e  # noqa: PLC0415 - тест проверяет модуль сценариев

    events: list[str] = []
    statements: list[tuple[str, tuple[Any, ...]]] = []

    class _Transaction:
        async def __aenter__(self) -> None:
            events.append('begin')

        async def __aexit__(self, *_exc: object) -> bool:
            events.append('commit')
            return False

    class _Connection:
        def transaction(self) -> _Transaction:
            return _Transaction()

        async def execute(self, statement: str, *args: Any) -> str:
            events.append('execute')
            statements.append((statement, args))
            return 'DELETE 0'

        async def close(self) -> None:
            events.append('close')

    connection = _Connection()

    async def _connect(**_kwargs: Any) -> _Connection:
        events.append('connect')
        return connection

    monkeypatch.setattr(e2e, '_plain_dsn', lambda: 'postgresql://e2e:secret@localhost:5432/sisyphus_e2e')
    monkeypatch.setattr(e2e.asyncpg, 'connect', _connect)

    e2e._cleanup_database()

    assert events[0] == 'connect'
    assert events[1] == 'begin'
    assert events[-2:] == ['commit', 'close']
    assert len(statements) == len(e2e._CLEANUP_USER_DELETES) + 2
    assert statements[0] == ('DELETE FROM app.sessions WHERE user_id = $1', (e2e._E2E_USER,))
    assert statements[1][0].startswith('UPDATE app.users SET palette = NULL')
    assert statements[1][1] == (e2e._E2E_USER, 'ru')
    for statement, args in statements[2:]:
        assert 'user_id = $1' in statement
        assert args == (e2e._E2E_USER,)
