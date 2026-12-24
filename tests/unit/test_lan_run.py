"""LAN-режим: origin'ы и адрес машины для доступа с телефона."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from scripts.dev import lan_run

from src.ui_reflex.runtime.framework_config import DEFAULT_BACKEND_PORT

if TYPE_CHECKING:
    import pytest


def test_lan_port_reuses_backend_port_constant() -> None:
    """LAN-режим печатает и добавляет origin на том же порту backend."""
    assert lan_run.PORT == DEFAULT_BACKEND_PORT
    assert f':{DEFAULT_BACKEND_PORT}' in lan_run.lan_origin('192.168.0.104')


class _FakeSocket:
    """Сокет-заглушка: выбор интерфейса без сети."""

    def __init__(self, address: str, error: OSError | None = None) -> None:
        self._address = address
        self._error = error
        self.closed = False

    def connect(self, _target: tuple[str, int]) -> None:
        if self._error is not None:
            raise self._error

    def getsockname(self) -> tuple[str, int]:
        return (self._address, 54321)

    def close(self) -> None:
        self.closed = True


def test_lan_origin_uses_port_of_build() -> None:
    """Origin — тот же порт, что слушает сборка: иначе CORS не совпадёт."""
    assert lan_run.lan_origin('192.168.0.104') == f'http://192.168.0.104:{DEFAULT_BACKEND_PORT}'


def test_origins_keep_loopback_and_add_lan() -> None:
    """LAN-режим не отключает локальные origin'ы: проверки на машине остаются."""
    origins = lan_run._origins('192.168.0.104').split(',')

    assert 'http://192.168.0.104:8913' in origins
    assert 'http://localhost:8913' in origins
    assert 'http://127.0.0.1:8913' in origins


def test_pick_host_prefers_home_wifi(monkeypatch: pytest.MonkeyPatch) -> None:
    """Домашний Wi-Fi важнее VPN: телефон в той же сети, а не в туннеле."""
    monkeypatch.delenv('SISYPHUS_LAN_HOST', raising=False)
    monkeypatch.setattr(lan_run, 'candidate_addresses', lambda: ['100.66.20.9', '192.168.0.104'])

    assert lan_run.pick_host() == '192.168.0.104'


def test_pick_host_respects_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явный адрес побеждает эвристику: оператор знает свою сеть лучше."""
    monkeypatch.setenv('SISYPHUS_LAN_HOST', '10.0.0.5')

    assert lan_run.pick_host() == '10.0.0.5'


def test_local_ipv4_returns_interface_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Адрес берётся у выбранного интерфейса без отправки пакетов."""
    fake = _FakeSocket('192.168.0.104')
    monkeypatch.setattr(lan_run.socket, 'socket', lambda *args, **kwargs: fake)

    assert lan_run.local_ipv4() == '192.168.0.104'
    assert fake.closed is True


def test_local_ipv4_falls_back_to_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без сети скрипт не падает: печатает loopback и подсказку про firewall."""
    fake = _FakeSocket('127.0.0.1', error=OSError('no route'))
    monkeypatch.setattr(lan_run.socket, 'socket', lambda *args, **kwargs: fake)

    assert lan_run.local_ipv4() == '127.0.0.1'


def test_main_sets_lan_env_and_keeps_registration_closed(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    """LAN-режим не открывает регистрацию и выключает Secure-cookie только явно."""
    captured: dict[str, object] = {}

    def _call(command: list[str], *, env: dict[str, str], cwd: object) -> int:
        captured['command'] = command
        captured['env'] = env
        return 0

    # `main` выбирает адрес через `pick_host`, а тот спрашивает реальные
    # интерфейсы машины: без подмены тест зависел бы от сети хоста.
    monkeypatch.setattr(lan_run, 'pick_host', lambda: '192.168.0.104')
    monkeypatch.setattr(lan_run, 'candidate_addresses', list)
    monkeypatch.setattr(lan_run.subprocess, 'call', _call)

    assert lan_run.main() == 0
    env = captured['env']
    assert isinstance(env, dict)
    assert env['SISYPHUS_BACKEND_HOST'] == '0.0.0.0'  # noqa: S104 - проверяем LAN-режим, не биндим
    assert env['SISYPHUS_SESSION_COOKIE_SECURE'] == '0'
    assert env['SISYPHUS_REGISTRATION_ENABLED'] == '0'
    assert 'http://192.168.0.104:8913' in env['SISYPHUS_CORS_ALLOWED_ORIGINS']
    assert 'LAN UI: http://192.168.0.104:8913' in capsys.readouterr().out
