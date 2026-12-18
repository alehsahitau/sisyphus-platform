"""Реэкспорт компонентов workspace по разделам."""

from __future__ import annotations

from src.ui_reflex.workspace.components.helpers import (
    _empty_row,
    _empty_state,
    _form_field,
    _form_panel,
    _kv,
    _list_row,
    _notice,
    _primary,
)
from src.ui_reflex.workspace.components.history import (
    _conversation_row,
    _decision_row,
    _history_content,
    _run_activity_row,
    _run_row,
)
from src.ui_reflex.workspace.components.mcp import (
    _mcp_content,
    _mcp_server_card,
    _mcp_tool_row,
)
from src.ui_reflex.workspace.components.memory import (
    _memory_card,
    _memory_content,
)
from src.ui_reflex.workspace.components.research import research_content
from src.ui_reflex.workspace.components.review import _review_content
from src.ui_reflex.workspace.components.settings import (
    _doc_row,
    _docs_content,
    _llm_provider_card,
    _settings_content,
)
from src.ui_reflex.workspace.components.shell import (
    _authenticated_shell,
    _content,
    _header,
    _hidden_nav_targets,
    _login_page,
    _nav_item,
    _placeholder_content,
    _sidebar,
    workspace_page,
)
from src.ui_reflex.workspace.components.today import (
    _queue_card,
    _today_content,
)

__all__ = [
    '_authenticated_shell',
    '_content',
    '_conversation_row',
    '_decision_row',
    '_doc_row',
    '_docs_content',
    '_empty_row',
    '_empty_state',
    '_form_field',
    '_form_panel',
    '_header',
    '_hidden_nav_targets',
    '_history_content',
    '_kv',
    '_list_row',
    '_llm_provider_card',
    '_login_page',
    '_mcp_content',
    '_mcp_server_card',
    '_mcp_tool_row',
    '_memory_card',
    '_memory_content',
    '_nav_item',
    '_notice',
    '_placeholder_content',
    '_primary',
    '_queue_card',
    '_review_content',
    '_run_activity_row',
    '_run_row',
    '_settings_content',
    '_sidebar',
    '_today_content',
    'research_content',
    'workspace_page',
]
