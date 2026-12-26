"""Протокол представления раздела памяти для его функций-коллабораторов."""

from __future__ import annotations

from typing import Any, Protocol

from src.application.errors import SourceUnavailableError

__all__ = ['MemoryStateView', '_facade']


class MemoryStateView(Protocol):
    """Поля раздела памяти, которые обновляют загрузки и мутации."""

    locale: str
    memory_loaded: bool
    memory_load_error: bool
    memory_enabled: bool
    memory_curator_enabled: bool
    memory_user_skills_enabled: bool
    memory_tab: str
    memory_notice: str
    memory_notice_kind: str
    memory_active_revision: int
    memory_read_paused: bool
    memory_update_paused: bool
    memory_last_curated_at: str
    memory_last_curated_at_iso: str
    memory_max_file_bytes: int
    memory_core_max_chars: int
    memory_history_limit: int
    memory_history_retention_days: int
    memory_files: list[dict[str, str]]
    memory_selected_path: str
    memory_editor_path: str
    memory_editor_content: str
    memory_editor_initial: str
    memory_editor_is_new: bool
    memory_file_revision: int
    memory_editor_size_bytes: int
    memory_file_conflict: bool
    memory_saving: bool
    memory_deleting_path: str
    memory_forgetting: bool
    memory_history: list[dict[str, str]]
    memory_history_loaded: bool
    memory_history_loading: bool
    memory_selected_revision: int
    memory_diff: list[dict[str, str]]
    memory_diff_loading: bool
    memory_diff_can_restore: bool
    memory_restoring: bool
    memory_inbox: list[dict[str, str]]
    memory_inbox_count: int
    memory_inbox_loaded: bool
    memory_inbox_loading: bool
    memory_inbox_busy_id: str
    memory_skills: list[dict[str, str]]
    memory_skills_loaded: bool
    memory_skills_loading: bool
    memory_skill_editing: bool
    memory_skill_original_id: str
    memory_skill_revision: str
    memory_skill_saving: bool
    memory_skill_deleting: str
    memory_skill_name: str
    memory_skill_description: str
    memory_skill_when_to_use: str
    memory_skill_when_not_to_use: str
    memory_skill_steps: str
    memory_skill_boundaries: str
    memory_skill_verification: str
    memory_curation_job_id: str
    memory_curation_status: str
    memory_curation_error_code: str
    memory_curation_requesting: bool
    memory_curation_polling: bool
    memory_curation_polls: int
    memory_curation_poll_errors: int
    memory_skill_curator_enabled: bool
    memory_skill_automode_enabled: bool
    memory_skill_curator_paused: bool
    memory_skill_curator_schedule_days: int
    memory_skill_last_curated_at: str
    memory_skill_last_curated_at_iso: str
    memory_skill_curation_status: str
    memory_skill_curation_job_id: str
    memory_skill_curation_error_code: str
    memory_skill_curation_requesting: bool
    memory_skill_curation_polling: bool
    memory_skill_curation_polls: int
    memory_skill_curation_poll_errors: int
    memory_skill_proposals: list[dict[str, str]]
    memory_skill_proposals_loaded: bool
    memory_skill_proposals_loading: bool
    memory_skill_proposal_filter: str
    memory_skill_proposals_busy_id: str
    memory_skill_proposal_id: str
    memory_skill_proposal_detail: dict[str, str]
    memory_skill_proposal_diff: list[dict[str, str]]
    memory_skill_proposal_loading: bool
    memory_skill_proposal_editing: bool
    memory_skill_proposal_saving: bool


def _facade(container: Any) -> Any:
    """Вернуть прикладной фасад памяти; отсутствие поля — явная недоступность."""
    facade = getattr(container, 'memory_ui_service', None)
    if facade is None:
        raise SourceUnavailableError('Файловая память недоступна.')
    return facade
