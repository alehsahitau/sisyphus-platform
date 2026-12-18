"""Общий кэш подтверждения credential: окно, stale-fallback, prune и гонка обновления."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from src.application.identity.confirmation import ConfirmationCache

if TYPE_CHECKING:
    from collections.abc import Callable


def _cache(
    now: Callable[[], float],
    *,
    recheck: float = 5.0,
    stale: float = 60.0,
    max_entries: int = 1024,
) -> ConfirmationCache[str]:
    return ConfirmationCache(
        recheck_seconds=recheck,
        stale_limit_seconds=stale,
        max_entries=max_entries,
        clock=now,
    )


async def test_fresh_confirmation_reused_within_recheck_window() -> None:
    """Повтор внутри окна не вызывает резолвер; ключ — хеш, не сырой credential."""
    now = [100.0]
    calls: list[str] = []

    async def _resolve(token: str) -> str:
        calls.append(token)
        return 'verified'

    cache = _cache(lambda: now[0])
    first = await cache.confirm('secret-token', _resolve)
    second = await cache.confirm('secret-token', _resolve)

    assert first.fresh is True
    assert first.value == 'verified'
    assert second.fresh is False
    assert second.value == 'verified'
    assert calls == ['secret-token']
    assert 'secret-token' not in cache.entries
    assert cache.token_key('secret-token') in cache.entries


async def test_resolver_failure_uses_stale_cache_until_limit() -> None:
    """Сбой хранилища терпит последнее подтверждение не дольше stale-limit."""
    now = [100.0]

    async def _ok(_token: str) -> str:
        return 'verified'

    async def _fail(_token: str) -> None:
        raise RuntimeError('db down')

    cache = _cache(lambda: now[0])
    await cache.confirm('token-a', _ok)

    now[0] = 110.0
    stale = await cache.confirm('token-a', _fail)
    assert stale.value == 'verified'
    assert stale.stale is True
    assert isinstance(stale.error, RuntimeError)

    now[0] = 200.0
    failed = await cache.confirm('token-a', _fail)
    assert failed.value is None
    assert isinstance(failed.error, RuntimeError)
    assert cache.entries == {}


async def test_negative_resolution_invalidates_entry_and_is_not_cached() -> None:
    """Отказ резолвера удаляет прежнее подтверждение и не кэшируется."""
    now = [100.0]
    responses: list[str | None] = ['verified', None]

    async def _resolve(_token: str) -> str | None:
        return responses.pop(0)

    cache = _cache(lambda: now[0])
    assert (await cache.confirm('token-b', _resolve)).value == 'verified'
    now[0] = 106.0
    assert (await cache.confirm('token-b', _resolve)).value is None
    now[0] = 107.0
    assert (await cache.confirm('token-b', _resolve)).value is None


async def test_stale_none_does_not_remove_entry_updated_concurrently() -> None:
    """Отставший `None` не удаляет запись, которую параллельная проверка уже обновила."""
    now = [100.0]
    cache = _cache(lambda: now[0])
    key = cache.token_key('token-race')

    async def _resolve(_token: str) -> None:
        cache.entries[key] = (100.0, 'newer')

    outcome = await cache.confirm('token-race', _resolve)

    assert outcome.value is None
    assert cache.entries.get(key) == (100.0, 'newer')


async def test_prune_bounds_entries_and_forget_methods_clear_selected() -> None:
    """Кэш ограничен по числу записей; forget очищает конкретный credential/предикат."""
    now = [0.0]

    async def _resolve(token: str) -> str:
        return token

    cache = _cache(lambda: now[0], recheck=0.0, stale=10.0, max_entries=2)
    await cache.confirm('a', _resolve)
    await cache.confirm('b', _resolve)
    now[0] = 20.0
    await cache.confirm('c', _resolve)
    assert list(cache.entries.values()) == [(20.0, 'c')]

    await cache.confirm('d', _resolve)
    cache.forget('d')
    assert cache.token_key('d') not in cache.entries
    assert cache.forget_where(lambda value: value == 'c') == 1
    assert cache.entries == {}
    cache.clear()
    assert cache.entries == {}


@pytest.mark.parametrize('raw', ['', 'x'])
async def test_forget_ignores_empty_token_and_removes_present(raw: str) -> None:
    """`forget` безопасен для пустого значения и удаляет существующую запись."""
    cache = _cache(lambda: 0.0)

    async def _resolve(token: str) -> str:
        return token

    await cache.confirm('present', _resolve)
    cache.forget(raw)

    assert (cache.token_key('present') in cache.entries) is (raw != 'present')
    cached: Any = cache.entries
    assert isinstance(cached, dict)
