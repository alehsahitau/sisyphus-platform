"""Проекция application-событий в состояние чата (без импорта Reflex).

Зачем отдельный слой: правила отображения (дельты, финал, карточки HITL, отмена)
тестируются как чистые функции, а `state.py` только синхронизирует результат с
`rx.State`. Это же позволяет переиспользовать проекцию в будущем другом UI.

Пакет разделён по ответственности: `chat` — редуктор запуска, `workspace` —
read-модели рабочей области, `types` — общие структуры данных. Публичный
контракт остаётся здесь, чтобы потребители не зависели от раскладки файлов.
"""

from __future__ import annotations

from src.ui_reflex.projection.chat import (
    STOP_STATUSES,
    ChatView,
    run_activity_view,
    terminal_notice,
)
from src.ui_reflex.projection.types import SubagentCardView
from src.ui_reflex.projection.workspace import (
    RUN_STATUS_TONES,
    approval_view,
    decision_history_view,
    iso_moment_value,
    mcp_server_view,
    mcp_tool_view,
    memory_view,
    proposal_queue_view,
    run_status_label,
    run_view,
    share_link_view,
)

__all__ = [
    'RUN_STATUS_TONES',
    'STOP_STATUSES',
    'ChatView',
    'SubagentCardView',
    'approval_view',
    'decision_history_view',
    'iso_moment_value',
    'mcp_server_view',
    'mcp_tool_view',
    'memory_view',
    'proposal_queue_view',
    'run_activity_view',
    'run_status_label',
    'run_view',
    'share_link_view',
    'terminal_notice',
]
