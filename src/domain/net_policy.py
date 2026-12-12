"""Сетевая политика домена: какие адреса запрещены для внешнего I/O.

Один список на три потребителя — LLM-провайдера, пользовательский MCP-сервер и
SSRF-гард внешнего чтения. Копии уже расходились: в MCP имя нормализовалось
(`rstrip('.')`, `casefold`), в двух других — нет, поэтому правка правила
доезжала не до всех. Нормализация теперь внутри проверки, а проверка IP-адреса
остаётся у транспорта: у провайдера и MCP разные правила reserved/global.
"""

from __future__ import annotations

__all__ = ['FORBIDDEN_HOSTS', 'FORBIDDEN_SUFFIXES', 'MAX_URL_CHARS', 'is_forbidden_host']

#: Loopback, metadata-сервисы облака и их короткие имена.
FORBIDDEN_HOSTS: frozenset[str] = frozenset(
    {
        'localhost',
        'localhost.localdomain',
        'metadata',
        'metadata.google.internal',
    }
)

#: Суффиксы внутренних зон: `.local`, `.internal` и домашние сети.
FORBIDDEN_SUFFIXES: tuple[str, ...] = ('.local', '.internal', '.home.arpa', '.lan')

#: Максимальная длина URL провайдера или MCP-сервера.
MAX_URL_CHARS = 2048


def is_forbidden_host(host: str) -> bool:
    """Проверить имя хоста на loopback, metadata и внутренние зоны.

    Имя нормализуется здесь, а не у вызывающих: `LocalHost.` и `LOCALHOST`
    должны попадать под тот же запрет, что и точное имя.

    Args:
        host: Имя хоста из разобранного URL.

    Returns:
        `True`, если хост запрещён для внешнего вызова.
    """
    normalized = host.rstrip('.').casefold()
    return normalized in FORBIDDEN_HOSTS or normalized.endswith(FORBIDDEN_SUFFIXES)
