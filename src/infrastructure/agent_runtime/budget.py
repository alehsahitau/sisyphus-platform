"""Сведение исходов инструментов и тарифов модели к значениям для статуса запуска.

Модуль без состояния и без зависимостей от исполнителя: и проекция, и executor
спрашивают одну таблицу исходов, поэтому правило «что считать ошибкой» живёт в
одном месте.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.agent_core.models.settings import ModelPricingSection
    from src.application.tool_events import ToolOutcome


def _default_price_resolver(provider: str | None, model: str) -> ModelPricingSection | None:
    """Вернуть тариф модели из `config/llm.toml` (по умолчанию цены не заданы)."""
    from src.agent_core.models import LLMConfig  # noqa: PLC0415 - ленивый импорт конфигурации

    return LLMConfig.load().price_for(provider, model)


def _delegation_final_status(outcome: ToolOutcome) -> str:
    """Свести итог вызова субагента к терминальному статусу карточки."""
    if outcome in {'ok', 'empty'}:
        return 'complete'
    if outcome == 'cancelled':
        return 'cancelled'
    return 'error'


def _tool_outcome(status: str, code: str) -> ToolOutcome:  # noqa: PLR0911 - короткая таблица исходов
    """Свести статус конверта инструмента к итогу для интерфейса.

    `not_found` — это пустой результат, а не сбой: «ничего не найдено» нельзя
    показывать как ошибку выполнения.
    """
    if code == 'not_found':
        return 'empty'
    if code == 'unknown_outcome':
        return 'unknown'
    if code:
        # Код ошибки важнее статуса: конверт может быть `ok` с неизвестным исходом.
        return 'error'
    if status == 'ok':
        return 'ok'
    if status in {'error', 'unavailable', 'denied'}:
        return 'error'
    if status in {'cancelled', 'interrupted'}:
        return 'cancelled'
    return 'unknown'
