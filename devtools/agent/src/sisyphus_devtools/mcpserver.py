"""MCP-сервер dev-toolkit: структурированные инструменты вместо shell-разбора.

Сервер локальный (stdio) и read-only: `doctor`, проверки, диагностика запусков,
чтение Phoenix и валидация шаблонов клиентов. `check` синхронный и может идти
минуты; полный лог шагов и артефакты даёт CLI (`make agent-check`).
"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.mcpserver import MCPServer

from sisyphus_devtools import __version__, commands, diagnostics, phoenix_read
from sisyphus_devtools.report import Result

INSTRUCTIONS = """Read-only диагностика Sisyphus для coding-agent.

Порядок: doctor → run_diagnose → phoenix_trace → гипотеза → regression-тест.
Статусы не улучшаются: skipped/blocked означают, что данных или предусловий нет;
warn — проверка выполнена и нашла процессный риск (например, устаревший git-индекс).
Тексты сообщений, пользовательские данные и секреты инструменты не возвращают.
"""

server = MCPServer(
    name='sisyphus-devtools',
    title='Sisyphus devtools',
    version=__version__,
    instructions=INSTRUCTIONS,
)


def _payload(result: Result) -> dict[str, Any]:
    return result.as_dict()


@server.tool()
def doctor() -> dict[str, Any]:
    """Проверить окружение, git-индекс, БД, Phoenix, порты и клиентские конфиги."""
    return _payload(commands.doctor())


@server.tool()
def check(scope: Literal['fast', 'ui'] = 'fast', timeout_seconds: float | None = None) -> dict[str, Any]:
    """Запустить быстрый контур (ruff/mypy/unit) или UI-приёмку с preflight."""
    return _payload(commands.check(scope=scope, timeout=timeout_seconds))


@server.tool()
def run_diagnose(run_id: str) -> dict[str, Any]:
    """Показать статус, lease, seq, метрики и счётчики событий запуска."""
    return _payload(diagnostics.diagnose(run_id))


@server.tool()
def run_bundle(run_id: str) -> dict[str, Any]:
    """Собрать санитизированный zip для review и вернуть путь к артефакту."""
    return _payload(diagnostics.bundle(run_id))


@server.tool()
def phoenix_projects() -> dict[str, Any]:
    """Перечислить проекты Phoenix без чтения их содержимого."""
    return _payload(phoenix_read.projects())


@server.tool()
def phoenix_trace(run_id: str, project: str | None = None, limit: int = 1000) -> dict[str, Any]:
    """Найти спаны запуска по run_id и вернуть техническое дерево без содержимого."""
    return _payload(phoenix_read.trace(run_id, project=project, limit=limit))


@server.tool()
def clients_validate(client: Literal['opencode', 'opencode-v1', 'claude', 'codex'] | None = None) -> dict[str, Any]:
    """Проверить шаблоны MCP-конфигов клиентов, ничего не записывая."""
    result = commands.validate_client(client) if client else commands.validate_all_clients()
    return _payload(result)


@server.tool()
def ui_status() -> dict[str, Any]:
    """Показать preflight UI и активную браузерную сессию (lock)."""
    from sisyphus_devtools.ui_session import status

    return status()


def main() -> None:
    """Запустить stdio MCP-сервер."""
    server.run('stdio')


if __name__ == '__main__':
    main()
