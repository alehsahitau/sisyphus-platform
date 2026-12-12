"""CLI выключения аккаунта: `python -m src.bootstrap.entrypoints.disable_user`.

Оператор выключает пользователя без удаления данных: `disabled_at` пишется
вместе с отзывом всех сессий одной транзакцией. Повторный вызов идемпотентен и
не сдвигает первое время выключения. В UI административной поверхности нет.
"""

from __future__ import annotations

import argparse

from src.bootstrap import create_bootstrap_container
from src.infrastructure.config.env import load_env_file
from src.infrastructure.runtime import run_compatible


def _parse_args() -> argparse.Namespace:
    """Разобрать аргументы CLI."""
    parser = argparse.ArgumentParser(description='Выключить пользователя Sisyphus.')
    parser.add_argument('--user-id', required=True, help='Стабильный user_id аккаунта.')
    return parser.parse_args()


async def _disable_user(args: argparse.Namespace) -> None:
    """Выключить аккаунт через composition root.

    Требуется PostgreSQL: in-memory «выключение» не переживает процесс и не
    отзывает сессии, поэтому такой прогон завершается отказом, а не фикцией.
    """
    container = await create_bootstrap_container()
    try:
        handle = await container.ensure_runtime_ready(
            check_llm_provider=False,
            run_startup_maintenance=False,
        )
        if not handle.is_postgres:
            raise SystemExit('Выключение требует PostgreSQL: in-memory состояние не переживает процесс.')
        await container.disable_user_use_case.execute(args.user_id)
        print(f'Аккаунт выключен, сессии отозваны: {args.user_id}')  # noqa: T201 - CLI-вывод
    finally:
        await container.aclose()


def main() -> None:
    """Точка входа CLI."""
    load_env_file()
    run_compatible(_disable_user(_parse_args()))


if __name__ == '__main__':
    main()
