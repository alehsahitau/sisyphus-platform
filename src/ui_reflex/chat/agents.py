"""Каталог продуктовых агентов для стартового экрана чата.

Источник — прикладной запрос контейнера, а не импорт `agent_core`: UI получает
уже нормализованные метаданные (`label`/`starter_message`). При одном общем
агенте переключатель не рисуется; сбой чтения не ломает welcome: серверный
дефолт продолжает работать через `modes` без выбранного агента.
"""

from __future__ import annotations

from typing import Any, Protocol

from src.infrastructure.logging import get_logger

__all__ = ['AgentCatalogView', 'load_agent_options']

_log = get_logger(__name__)


class AgentCatalogView(Protocol):
    """Поля состояния, которые заполняет каталог агентов."""

    agent_options: list[dict[str, str]]


async def load_agent_options(view: AgentCatalogView, container: Any) -> None:
    """Прочитать каталог продуктовых агентов для переключателя стартового экрана.

    Сбой запроса не прерывает открытие чата: без каталога переключатель пуст,
    а ход уходит в серверный дефолт, как и до выбора.
    """
    query = getattr(container, 'list_agent_options_query', None)
    if query is None:
        view.agent_options = []
        return
    try:
        options = await query.execute()
    except Exception as exc:  # noqa: BLE001 - каталог не должен ломать чат
        _log.warning('reflex: каталог агентов не прочитан', extra={'error_type': type(exc).__name__})
        view.agent_options = []
        return
    view.agent_options = [
        {
            'agent_id': option.agent_id,
            'label': option.label,
            'starter_label': option.starter_label,
            'starter_message': option.starter_message,
            'is_default': 'true' if option.is_default else '',
        }
        for option in options
    ]
