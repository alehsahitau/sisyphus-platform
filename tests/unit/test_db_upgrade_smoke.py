"""CLI smoke апгрейда схемы: санитизация ошибок без подключения к БД."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import scripts.db.db_upgrade_smoke as smoke

if TYPE_CHECKING:
    from collections.abc import Mapping


@pytest.mark.parametrize(
    'raw_dsn',
    [
        'postgresql://smoke:super-secret@db:5432/sisyphus_smoke',
        'postgresql+asyncpg://smoke:super-secret@db:5432/sisyphus_smoke',
    ],
)
def test_main_sanitizes_dsn_on_smoke_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_dsn: str,
) -> None:
    """Ошибка smoke не печатает DSN и пароль в stderr."""
    monkeypatch.setenv('UPGRADE_SMOKE_DATABASE_URL', raw_dsn)

    def _fail(awaitable: object, **kwargs: Mapping[str, object]) -> None:
        del kwargs
        close = getattr(awaitable, 'close', None)
        if callable(close):
            close()
        raise RuntimeError(f'не удалось подключиться к {raw_dsn}')

    monkeypatch.setattr(smoke, 'run_compatible', _fail)

    code = smoke.main([])
    stderr = capsys.readouterr().err

    assert code == 1
    assert 'RuntimeError' in stderr
    assert 'super-secret' not in stderr
    assert raw_dsn not in stderr
