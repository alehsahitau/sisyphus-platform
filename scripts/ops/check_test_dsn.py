"""Проверка DSN тестовой БД перед DB-gate.

`make check-db` не должен падать трейсбеком pytest: без явной переменной
`SISYPHUS_TEST_DATABASE_URL` интеграционные тесты обязаны остановиться с
понятной инструкцией. Fallback на dev-DSN запрещён: иначе гейт проверял бы
чужие данные.
"""

from __future__ import annotations

import os
import sys

__all__ = ['main']

_ENV = 'SISYPHUS_TEST_DATABASE_URL'

_MESSAGE = f"""\
{_ENV} не задан: DB-gate требует отдельную тестовую базу.
Пример (WSL -> Windows): cmd.exe /c "set {_ENV}=postgresql://user:pass@localhost:5432/sisyphus_test&& uv run pytest tests/integration -q --require-db"
Создать базу: make.exe db-setup (DB_MODE=direct) или см. docs/arch/deployment.md."""


def main() -> int:
    """Вернуть 2 с инструкцией, если переменная не задана; иначе 0."""
    if os.getenv(_ENV, '').strip():
        return 0
    print(_MESSAGE, file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
