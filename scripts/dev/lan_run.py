"""Запуск UI на LAN: адрес, CORS и cookie для доступа с телефона.

`make reflex-run` слушает loopback и не пускает другие устройства намеренно.
Этот скрипт — явный opt-in: он поднимает тот же prod-режим на `0.0.0.0`,
добавляет LAN-origin в CORS-allowlist и выключает `Secure`-cookie, потому что
по `http://` браузер её не отправит. Пароль/данные не меняются.

Внешний периметр держит firewall: скрипт печатает адрес и напоминает, что
порт открывается только в локальной подсети.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

__all__ = ['lan_origin', 'local_ipv4', 'main']

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts._bootstrap import REPO_ROOT as ROOT
from src.ui_reflex.runtime.framework_config import DEFAULT_BACKEND_PORT

PORT = DEFAULT_BACKEND_PORT


#: RFC 1918: `172.16.0.0/12` — приватный диапазон; WSL-адаптеры тоже сюда попадают.
_PRIVATE_172 = (16, 31)


def _rank(address: str) -> int:
    """Насколько адрес подходит для телефона в той же сети: меньше — лучше.

    Домашний Wi-Fi почти всегда `192.168/16`, поэтому он первый. Виртуальные
    адаптеры (WSL/Hyper-V, VPN `100.64/10`) дают рабочий адрес, но телефон в них
    не попадёт.
    """
    if address.startswith('192.168.'):
        return 0
    if address.startswith('10.'):
        return 1
    if address.startswith('172.') and _PRIVATE_172[0] <= int(address.split('.')[1]) <= _PRIVATE_172[1]:
        return 2
    if address.startswith('100.'):
        return 4
    return 3


def candidate_addresses() -> list[str]:
    """Все непустые локальные адреса машины, отсортированные по пригодности."""
    try:
        _, _, addresses = socket.gethostbyname_ex(socket.gethostname())
    except OSError:
        return []
    unique = {address for address in addresses if not address.startswith('127.')}
    return sorted(unique, key=lambda address: (_rank(address), address))


def local_ipv4() -> str:
    """Адрес по маршруту по умолчанию; `127.0.0.1`, если сети нет.

    UDP-сокет не отправляет пакеты: он лишь заставляет ОС выбрать интерфейс.
    При нескольких адаптерах (VPN, WSL) адрес всё равно может оказаться не тем,
    поэтому `main` печатает все кандидаты и подсказывает `SISYPHUS_LAN_HOST`.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(('192.0.2.1', 9))
        return str(probe.getsockname()[0])
    except OSError:
        return '127.0.0.1'
    finally:
        probe.close()


def pick_host() -> str:
    """Адрес для ссылки: явный env, иначе домашний Wi-Fi, иначе маршрут по умолчанию.

    `192.168/16` — типичная домашняя сеть, и телефон почти всегда в ней; VPN
    или WSL-адаптер дают рабочий адрес, но не для телефона.
    """
    override = os.getenv('SISYPHUS_LAN_HOST', '').strip()
    if override:
        return override
    candidates = candidate_addresses()
    home = next((address for address in candidates if address.startswith('192.168.')), '')
    return home or local_ipv4()


def lan_origin(host: str) -> str:
    """Origin, который должен попасть в allowlist для доступа по этому адресу."""
    return f'http://{host}:{PORT}'


def _origins(host: str) -> str:
    """Loopback + LAN: локальные проверки не должны ломаться из-за LAN-режима."""
    return ','.join(
        (
            lan_origin(host),
            f'http://localhost:{PORT}',
            f'http://127.0.0.1:{PORT}',
        )
    )


def main() -> int:
    """Поднять UI на всех интерфейсах и напечатать адрес для телефона."""
    host = pick_host()
    env = {
        **os.environ,
        'SISYPHUS_BACKEND_HOST': '0.0.0.0',  # noqa: S104 - явный opt-in, периметр держит firewall
        'SISYPHUS_CORS_ALLOWED_ORIGINS': _origins(host),
        'SISYPHUS_SESSION_COOKIE_SECURE': '0',
        'SISYPHUS_REGISTRATION_ENABLED': '0',
    }
    print(f'LAN UI: {lan_origin(host)}', flush=True)
    others = [candidate for candidate in candidate_addresses() if candidate != host]
    if others:
        print(f'Другие адреса машины: {", ".join(others)}', flush=True)
        print('Если телефон в другой подсети — задайте SISYPHUS_LAN_HOST=<адрес>.', flush=True)
    print(
        'Если телефон не открывает адрес — разрешите входящий TCP '
        f'{PORT} для локальной подсети в Windows Firewall (сеть «Частная»).',
        flush=True,
    )
    return subprocess.call([sys.executable, '-m', 'src.ui_reflex.run'], env=env, cwd=ROOT)


if __name__ == '__main__':
    raise SystemExit(main())
