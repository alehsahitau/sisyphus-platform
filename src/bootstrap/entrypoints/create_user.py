"""CLI provisioning пользователя: `python -m src.bootstrap.entrypoints.create_user`.

Публичной регистрации нет: пользователи создаются оператором. Пароль читается
через `getpass` или `--password` (последнее — только для автоматизации).

Пул и пользовательский репозиторий создаёт composition root, а не этот модуль.
CLI требует PostgreSQL и завершается отказом без него: in-memory пользователь
не переживает процесс, поэтому «успешное» создание было бы фикцией.
"""

from __future__ import annotations

import argparse
import getpass
from uuid import uuid4

from src.bootstrap import create_bootstrap_container
from src.infrastructure.config.env import load_env_file
from src.infrastructure.runtime import run_compatible


def _parse_args() -> argparse.Namespace:
    """Разобрать аргументы CLI."""
    parser = argparse.ArgumentParser(description='Создать пользователя Sisyphus.')
    parser.add_argument('--username', required=True, help='Логин (нормализуется в lower-case).')
    parser.add_argument('--password', help='Пароль; если не задан — интерактивный ввод.')
    parser.add_argument('--user-id', default='', help='Стабильный user_id (по умолчанию usr_<hex>).')
    parser.add_argument('--role', default='user', choices=('user', 'admin'), help='Роль доступа.')
    return parser.parse_args()


async def _create_user(args: argparse.Namespace) -> None:
    """Создать пользователя в `app.users` через composition root.

    Ввод валидируется до инициализации рантайма: `ensure_runtime_ready` открывает
    пул, регистрирует MCP и создаёт env-bootstrap-пользователя, поэтому пустой
    пароль не должен оставлять эти side effects. Цена порядка — без PostgreSQL
    отказ появляется только после ввода пароля.
    """
    password = args.password or getpass.getpass('Пароль: ')
    if not password:
        raise SystemExit('Пароль не может быть пустым.')
    user_id = args.user_id.strip() or f'usr_{uuid4().hex[:12]}'
    container = await create_bootstrap_container()
    try:
        handle = await container.ensure_runtime_ready(
            check_llm_provider=False,
            run_startup_maintenance=False,
        )
        if not handle.is_postgres:
            raise SystemExit('Provisioning требует PostgreSQL: in-memory пользователь не переживает процесс.')
        user = await container.provision_user(
            user_id=user_id,
            username=args.username,
            password=password,
            role=args.role,
        )
        print(  # noqa: T201 - CLI-вывод provisioning
            f'Создан/найден пользователь: {user.id} ({user.username}, роль {user.role})'
        )
    finally:
        await container.aclose()


def main() -> None:
    """Точка входа CLI."""
    load_env_file()
    run_compatible(_create_user(_parse_args()))


if __name__ == '__main__':
    main()
