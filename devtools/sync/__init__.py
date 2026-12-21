"""devtools.sync — инструменты повторяющегося синка Sisyphus -> sisyphus-platform.

Пакет живёт вне `src/`, не импортируется продуктовым кодом и не меняет
исходный Sisyphus. Команды: `status`, `plan`, `snapshot`, `briefs`, `verify`,
`record`, `mirror`, `domain-trace`, `db-check`, `gates`.
"""

from __future__ import annotations

__all__: list[str] = ['__version__']

__version__ = '1.0.0'
