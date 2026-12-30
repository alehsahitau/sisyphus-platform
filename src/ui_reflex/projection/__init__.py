"""Проекция application-событий в состояние чата (без импорта Reflex).

Зачем отдельный слой: правила отображения (дельты, финал, карточки HITL, отмена)
тестируются как чистые функции, а `state.py` только синхронизирует результат с
`rx.State`. Это же позволяет переиспользовать проекцию в будущем другом UI.

Пакет разделён по ответственности: `chat` — редуктор запуска, `workspace` —
read-модели рабочей области, `types` — общие структуры данных. Публичный
контракт остаётся здесь, чтобы потребители не зависели от раскладки файлов.
"""

from __future__ import annotations

from src.application.tool_events import MAX_ARGS_PREVIEW, MAX_RESULT_PREVIEW
from src.ui_reflex.projection.background_tasks import (
    BACKGROUND_TASK_STATUS_KEYS,
    BACKGROUND_TASK_STATUS_TONES,
    background_task_row,
    background_task_status_label,
    background_task_status_tone,
    background_tasks_key,
    background_tasks_state_key,
    subagent_task_agent_label,
    subagent_task_error_label,
)
from src.ui_reflex.projection.chat import (
    ACTIVITY_LIMIT,
    MAX_CARD_TEXT,
    STOP_STATUSES,
    ChatView,
    activity_group_from_events,
    run_activity_view,
    terminal_notice,
    terminal_restore_notice,
)
from src.ui_reflex.projection.skill_curator import (
    skill_proposal_detail_view,
    skill_proposal_diff_rows,
    skill_proposal_row,
    skill_schedule_row,
)
from src.ui_reflex.projection.status import RUN_STATUS_KEYS, RUN_STATUS_TONES, run_status_label
from src.ui_reflex.projection.types import SubagentCardView
from src.ui_reflex.projection.workspace import (
    approval_view,
    decision_history_view,
    iso_moment_value,
    mcp_server_view,
    mcp_tool_view,
    memory_diff_rows,
    memory_file_row,
    memory_inbox_row,
    memory_revision_row,
    memory_skill_row,
    proposal_queue_view,
    run_view,
    share_link_view,
)

__all__ = [
    'ACTIVITY_LIMIT',
    'BACKGROUND_TASK_STATUS_KEYS',
    'BACKGROUND_TASK_STATUS_TONES',
    'MAX_ARGS_PREVIEW',
    'MAX_CARD_TEXT',
    'MAX_RESULT_PREVIEW',
    'RUN_STATUS_KEYS',
    'RUN_STATUS_TONES',
    'STOP_STATUSES',
    'ChatView',
    'SubagentCardView',
    'activity_group_from_events',
    'approval_view',
    'background_task_row',
    'background_task_status_label',
    'background_task_status_tone',
    'background_tasks_key',
    'background_tasks_state_key',
    'decision_history_view',
    'iso_moment_value',
    'mcp_server_view',
    'mcp_tool_view',
    'memory_diff_rows',
    'memory_file_row',
    'memory_inbox_row',
    'memory_revision_row',
    'memory_skill_row',
    'proposal_queue_view',
    'run_activity_view',
    'run_status_label',
    'run_view',
    'share_link_view',
    'skill_proposal_detail_view',
    'skill_proposal_diff_rows',
    'skill_proposal_row',
    'skill_schedule_row',
    'subagent_task_agent_label',
    'subagent_task_error_label',
    'terminal_notice',
    'terminal_restore_notice',
]
