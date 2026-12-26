"""Состояние раздела «Память»: файлы, история, предложения, скиллы и куратор.

Read-модель строится в `sections/memory.py`; здесь только JSON-примитивы и
явные обработчики. UI не исполняет граф: «Актуализировать память» ставит
durable-задачу через use case, а статус читается запросом до терминала.
"""

from __future__ import annotations

from collections.abc import AsyncIterator  # noqa: TC003 - Reflex резолвит аннотации в рантайме
from typing import Any

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.bootstrap import get_app_container
from src.ui_reflex.i18n import resolve
from src.ui_reflex.runtime import notify_runtime
from src.ui_reflex.workspace.derivations import normalize_memory_tab
from src.ui_reflex.workspace.sections import memory as memory_section, memory_skill_proposals as skill_proposals_section
from src.ui_reflex.workspace.support import ensure_principal

__all__ = ['MemoryState']

_CURATION_STATUS_KEYS: dict[str, str] = {
    'pending': 'workspace.memory.curation_status_pending',
    'running': 'workspace.memory.curation_status_running',
    'completed': 'workspace.memory.curation_status_completed',
    'no_changes': 'workspace.memory.curation_status_no_changes',
    'discarded': 'workspace.memory.curation_status_discarded',
    'failed': 'workspace.memory.curation_status_failed',
}

_CURATION_STATUS_TONES: dict[str, str] = {
    'pending': 'warning',
    'running': 'warning',
    'completed': 'success',
    'no_changes': 'neutral',
    'discarded': 'neutral',
    'failed': 'danger',
}


class MemoryState(rx.State):
    """Память владельца: файлы, история ревизий, inbox, скиллы и паузы."""

    #: Язык интерфейса из подтверждённой сессии — зеркало для read-моделей.
    locale: str = DEFAULT_LOCALE
    memory_loaded: bool = False
    memory_load_error: bool = False
    memory_enabled: bool = False
    memory_curator_enabled: bool = False
    memory_user_skills_enabled: bool = False
    memory_tab: str = 'files'
    memory_notice: str = ''
    memory_notice_kind: str = 'info'
    memory_active_revision: int = 0
    memory_read_paused: bool = False
    memory_update_paused: bool = False
    memory_last_curated_at: str = ''
    memory_last_curated_at_iso: str = ''
    memory_max_file_bytes: int = 0
    memory_core_max_chars: int = 0
    memory_history_limit: int = 0
    memory_history_retention_days: int = 0
    memory_files: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    memory_selected_path: str = ''
    memory_editor_path: str = ''
    memory_editor_content: str = ''
    memory_editor_initial: str = ''
    memory_editor_is_new: bool = False
    memory_file_revision: int = 0
    memory_editor_size_bytes: int = 0
    memory_file_conflict: bool = False
    memory_saving: bool = False
    memory_deleting_path: str = ''
    memory_forgetting: bool = False
    memory_history: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    memory_history_loaded: bool = False
    memory_history_loading: bool = False
    memory_selected_revision: int = 0
    memory_diff: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    memory_diff_loading: bool = False
    memory_diff_can_restore: bool = False
    memory_restoring: bool = False
    memory_inbox: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    memory_inbox_count: int = 0
    memory_inbox_loaded: bool = False
    memory_inbox_loading: bool = False
    memory_inbox_busy_id: str = ''
    memory_skills: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    memory_skills_loaded: bool = False
    memory_skills_loading: bool = False
    memory_skill_editing: bool = False
    memory_skill_original_id: str = ''
    memory_skill_revision: str = ''
    memory_skill_saving: bool = False
    memory_skill_deleting: str = ''
    memory_skill_name: str = ''
    memory_skill_description: str = ''
    memory_skill_when_to_use: str = ''
    memory_skill_when_not_to_use: str = ''
    memory_skill_steps: str = ''
    memory_skill_boundaries: str = ''
    memory_skill_verification: str = ''
    memory_curation_job_id: str = ''
    memory_curation_status: str = ''
    memory_curation_error_code: str = ''
    memory_curation_requesting: bool = False
    memory_curation_polling: bool = False
    memory_curation_polls: int = 0
    memory_curation_poll_errors: int = 0
    memory_skill_curator_enabled: bool = False
    memory_skill_automode_enabled: bool = False
    memory_skill_curator_paused: bool = False
    memory_skill_curator_schedule_days: int = 0
    memory_skill_last_curated_at: str = ''
    memory_skill_last_curated_at_iso: str = ''
    memory_skill_curation_job_id: str = ''
    memory_skill_curation_status: str = ''
    memory_skill_curation_error_code: str = ''
    memory_skill_curation_requesting: bool = False
    memory_skill_curation_polling: bool = False
    memory_skill_curation_polls: int = 0
    memory_skill_curation_poll_errors: int = 0
    memory_skill_proposals: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    memory_skill_proposals_loaded: bool = False
    memory_skill_proposals_loading: bool = False
    memory_skill_proposal_filter: str = 'all'
    memory_skill_proposals_busy_id: str = ''
    memory_skill_proposal_id: str = ''
    memory_skill_proposal_detail: dict[str, str] = {}  # noqa: RUF012 - class-level state Reflex
    memory_skill_proposal_diff: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    memory_skill_proposal_loading: bool = False
    memory_skill_proposal_editing: bool = False
    memory_skill_proposal_saving: bool = False
    #: Активный LISTEN/NOTIFY: быстрый опрос выключен, редкая сверка + wake.
    notify_active: bool = False
    notify_poll_ms: int = 12_000

    @rx.var
    def has_memory_files(self) -> bool:
        """Есть ли файлы в активной ревизии."""
        return bool(self.memory_files)

    @rx.var
    def has_memory_history(self) -> bool:
        """Есть ли ревизии для истории."""
        return bool(self.memory_history)

    @rx.var
    def has_memory_diff(self) -> bool:
        """Есть ли строки diff выбранной ревизии."""
        return bool(self.memory_diff)

    @rx.var
    def has_memory_inbox(self) -> bool:
        """Есть ли pending-предложения inbox."""
        return bool(self.memory_inbox)

    @rx.var
    def has_memory_skills(self) -> bool:
        """Есть ли пользовательские скиллы."""
        return bool(self.memory_skills)

    @rx.var
    def has_memory_skill_proposals(self) -> bool:
        """Есть ли предложения куратора в текущем окне."""
        return bool(self.memory_skill_proposals)

    @rx.var
    def memory_skill_curate_disabled(self) -> bool:
        """Ручной анализ диалогов недоступен: выключен куратор, пауза или задача идёт."""
        return not (
            self.memory_enabled
            and self.memory_skill_curator_enabled
            and not self.memory_skill_curator_paused
            and not self.memory_skill_curation_requesting
            and self.memory_skill_curation_status not in ('pending', 'running')
        )

    @rx.var
    def memory_skill_curator_status_key(self) -> str:
        """Машинный ключ состояния куратора скиллов для `data-*` и подписи."""
        return skill_proposals_section.skill_curator_status_key(self)

    @rx.var
    def memory_skill_curator_status_label(self) -> str:
        """Локализованная подпись состояния куратора скиллов."""
        return skill_proposals_section.skill_curator_status_label(self, self.locale)

    @rx.var
    def memory_skill_curator_status_tone(self) -> str:
        """Тон бейджа куратора скиллов без опоры только на цвет."""
        return skill_proposals_section.skill_curator_status_tone(self)

    @rx.var
    def memory_skill_curation_status_label(self) -> str:
        """Локализованная подпись статуса задачи куратора скиллов."""
        key = _CURATION_STATUS_KEYS.get(self.memory_skill_curation_status)
        return resolve(key, self.locale) if key else ''

    @rx.var
    def memory_skill_curation_status_tone(self) -> str:
        """Тон бейджа статуса задачи куратора скиллов."""
        return _CURATION_STATUS_TONES.get(self.memory_skill_curation_status, 'neutral')

    @rx.var
    def memory_skill_curation_fast_poll(self) -> bool:
        """Первые опросы статуса куратора скиллов идут чаще, затем интервал растёт."""
        return self.memory_skill_curation_polls < skill_proposals_section.SKILL_CURATION_FAST_POLLS

    @rx.var
    def memory_skill_curator_schedule_hint(self) -> str:
        """Подпись планового расписания куратора скиллов из политики."""
        return resolve(
            'workspace.memory.skill_curator_schedule_hint',
            self.locale,
            days=self.memory_skill_curator_schedule_days,
        )

    @rx.var
    def memory_skill_proposal_save_disabled(self) -> bool:
        """Сохранение правки предложения недоступно без открытой формы или во время запроса."""
        return not self.memory_skill_proposal_editing or self.memory_skill_proposal_saving

    @rx.var
    def memory_can_save(self) -> bool:
        """Можно ли сохранить файл: есть путь, изменения и нет конфликта."""
        if not self.memory_enabled or self.memory_saving or self.memory_file_conflict:
            return False
        if self.memory_editor_is_new:
            return bool(self.memory_editor_path.strip())
        return self.memory_editor_content != self.memory_editor_initial

    @rx.var
    def memory_save_disabled(self) -> bool:
        """Кнопка сохранения файла недоступна."""
        return not self.memory_can_save

    @rx.var
    def memory_restore_disabled(self) -> bool:
        """Откат недоступен для активной/невыбранной ревизии или во время запроса."""
        return not (
            self.memory_enabled
            and self.memory_selected_revision > 0
            and self.memory_diff_can_restore
            and not self.memory_restoring
        )

    @rx.var
    def memory_curate_disabled(self) -> bool:
        """Запрос актуализации недоступен: выключен куратор, пауза или задача идёт."""
        return not (
            self.memory_enabled
            and self.memory_curator_enabled
            and not self.memory_update_paused
            and not self.memory_curation_requesting
            and self.memory_curation_status not in ('pending', 'running')
        )

    @rx.var
    def memory_update_switch_disabled(self) -> bool:
        """Тумблер актуализации недоступен при выключенном кураторе."""
        return not self.memory_curator_enabled

    @rx.var
    def memory_skill_save_disabled(self) -> bool:
        """Сохранение скилла недоступно, пока форма закрыта или идёт запрос."""
        return not self.memory_skill_editing or self.memory_skill_saving

    @rx.var
    def memory_curation_fast_poll(self) -> bool:
        """Первые опросы статуса идут чаще, затем интервал растёт."""
        return self.memory_curation_polls < memory_section.CURATION_FAST_POLLS

    @rx.var
    def memory_selected_revision_key(self) -> str:
        """Строковый ключ выбранной ревизии для строк списка и события отката."""
        return str(self.memory_selected_revision) if self.memory_selected_revision > 0 else ''

    @rx.var
    def memory_active_revision_label(self) -> str:
        """Подпись активной ревизии или честное «ревизий ещё нет»."""
        if self.memory_active_revision > 0:
            return f'v{self.memory_active_revision}'
        return resolve('workspace.memory.active_revision_none', self.locale)

    @rx.var
    def memory_editor_meta_label(self) -> str:
        """Метаданные редактора: ревизия, текущий размер и лимит файла."""
        if self.memory_editor_is_new:
            return resolve(
                'workspace.memory.editor_meta_new',
                self.locale,
                size=self.memory_editor_size_bytes,
                limit=self.memory_max_file_bytes,
            )
        return resolve(
            'workspace.memory.editor_meta_existing',
            self.locale,
            revision=self.memory_file_revision,
            size=self.memory_editor_size_bytes,
            limit=self.memory_max_file_bytes,
        )

    @rx.var
    def memory_limits_hint(self) -> str:
        """Видимые лимиты файлов, ядра и хранения истории."""
        return resolve(
            'workspace.memory.limits_hint',
            self.locale,
            file_limit=self.memory_max_file_bytes,
            core_limit=self.memory_core_max_chars,
            history_limit=self.memory_history_limit,
            retention_days=self.memory_history_retention_days,
        )

    @rx.var
    def memory_diff_title(self) -> str:
        """Заголовок diff выбранной ревизии."""
        if self.memory_selected_revision <= 0:
            return ''
        return resolve(
            'workspace.memory.diff_title',
            self.locale,
            revision=f'v{self.memory_selected_revision}',
        )

    @rx.var
    def memory_skill_form_title(self) -> str:
        """Заголовок формы скилла: создание или редактирование."""
        key = (
            'workspace.memory.skill_form_edit_title'
            if self.memory_skill_original_id
            else 'workspace.memory.skill_form_new_title'
        )
        return resolve(key, self.locale)

    @rx.var
    def memory_read_status_label(self) -> str:
        """Текстовый статус чтения памяти рядом с тумблером."""
        key = (
            'workspace.memory.read_status_paused' if self.memory_read_paused else 'workspace.memory.read_status_active'
        )
        return resolve(key, self.locale)

    @rx.var
    def memory_read_status_tone(self) -> str:
        """Тон статуса чтения: пауза — предупреждение, работа — успех."""
        return 'warning' if self.memory_read_paused else 'success'

    @rx.var
    def memory_update_status_label(self) -> str:
        """Текстовый статус куратора рядом с тумблером актуализации."""
        if not self.memory_curator_enabled:
            return resolve('workspace.memory.curation_disabled', self.locale)
        key = (
            'workspace.memory.update_status_paused'
            if self.memory_update_paused
            else 'workspace.memory.update_status_active'
        )
        return resolve(key, self.locale)

    @rx.var
    def memory_update_status_tone(self) -> str:
        """Тон статуса актуализации без опоры только на цвет."""
        if not self.memory_curator_enabled:
            return 'neutral'
        return 'warning' if self.memory_update_paused else 'success'

    @rx.var
    def memory_curation_status_label(self) -> str:
        """Локализованная подпись статуса задачи куратора."""
        key = _CURATION_STATUS_KEYS.get(self.memory_curation_status)
        return resolve(key, self.locale) if key else ''

    @rx.var
    def memory_curation_status_tone(self) -> str:
        """Тон бейджа статуса задачи куратора."""
        return _CURATION_STATUS_TONES.get(self.memory_curation_status, 'neutral')

    async def load_section_data(self, container: Any, *, user_id: str, keep_notice: bool = False) -> None:
        """Plain-метод для оркестратора `_load_section('memory')`."""
        notify_runtime.sync_poll_state(self)
        await memory_section.load_memory_section(self, container, user_id=user_id, keep_notice=keep_notice)

    async def apply_route_query(
        self, container: Any, *, user_id: str, tab: str, revision: str, proposal: str = ''
    ) -> None:
        """Применить query-параметры перехода (вкладка, ревизия, предложение скилла)."""
        await memory_section.apply_route_query(
            self,
            container,
            user_id=user_id,
            tab=tab,
            revision=revision,
            proposal=proposal,
        )

    def reset_content(self) -> None:  # noqa: PLR0915 - полный сброс JSON-полей состояния
        """Убрать память и её состояние при смене/утрате principal."""
        self.locale = DEFAULT_LOCALE
        self.memory_loaded = False
        self.memory_load_error = False
        self.memory_enabled = False
        self.memory_curator_enabled = False
        self.memory_user_skills_enabled = False
        self.memory_tab = 'files'
        self.memory_notice = ''
        self.memory_notice_kind = 'info'
        self.memory_active_revision = 0
        self.memory_read_paused = False
        self.memory_update_paused = False
        self.memory_last_curated_at = ''
        self.memory_last_curated_at_iso = ''
        self.memory_max_file_bytes = 0
        self.memory_core_max_chars = 0
        self.memory_history_limit = 0
        self.memory_history_retention_days = 0
        self.memory_files = []
        self.memory_selected_path = ''
        self.memory_editor_path = ''
        self.memory_editor_content = ''
        self.memory_editor_initial = ''
        self.memory_editor_is_new = False
        self.memory_file_revision = 0
        self.memory_editor_size_bytes = 0
        self.memory_file_conflict = False
        self.memory_saving = False
        self.memory_deleting_path = ''
        self.memory_forgetting = False
        self.memory_history = []
        self.memory_history_loaded = False
        self.memory_history_loading = False
        self.memory_selected_revision = 0
        self.memory_diff = []
        self.memory_diff_loading = False
        self.memory_diff_can_restore = False
        self.memory_restoring = False
        self.memory_inbox = []
        self.memory_inbox_count = 0
        self.memory_inbox_loaded = False
        self.memory_inbox_loading = False
        self.memory_inbox_busy_id = ''
        self.memory_skills = []
        self.memory_skills_loaded = False
        self.memory_skills_loading = False
        self.memory_skill_editing = False
        self.memory_skill_original_id = ''
        self.memory_skill_revision = ''
        self.memory_skill_saving = False
        self.memory_skill_deleting = ''
        self.memory_skill_name = ''
        self.memory_skill_description = ''
        self.memory_skill_when_to_use = ''
        self.memory_skill_when_not_to_use = ''
        self.memory_skill_steps = ''
        self.memory_skill_boundaries = ''
        self.memory_skill_verification = ''
        self.memory_curation_job_id = ''
        self.memory_curation_status = ''
        self.memory_curation_error_code = ''
        self.memory_curation_requesting = False
        self.memory_curation_polling = False
        self.memory_curation_polls = 0
        self.memory_curation_poll_errors = 0
        skill_proposals_section.reset_skill_curator_content(self)
        self.notify_active = False
        self.notify_poll_ms = 12_000

    def clear_notice(self) -> None:
        """Уход из раздела не показывает прошлое сообщение и останавливает опрос."""
        self.memory_notice = ''
        self.memory_notice_kind = 'info'
        self.memory_curation_polling = False
        self.memory_skill_curation_polling = False

    @rx.event
    async def load_memory(self) -> None:
        """Перечитать раздел памяти после ошибки загрузки."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        container = get_app_container()
        self.memory_notice = ''
        self.memory_notice_kind = 'info'
        await memory_section.load_memory_section(self, container, user_id=user_id)
        await memory_section.ensure_tab_loaded(self, container, user_id=user_id, tab=self.memory_tab)

    @rx.event
    async def open_memory_tab(self, value: str | list[str]) -> AsyncIterator[None]:
        """Переключить вкладку памяти и лениво догрузить её данные."""
        tab = normalize_memory_tab(value)
        if tab is None:
            return
        if tab != self.memory_tab:
            self.memory_tab = tab
            if tab == 'skills' and self.memory_enabled:
                # Кадр после yield рисует вкладку до первого запроса: без флага
                # «загружается» пустой список предложений выглядел бы ошибкой.
                if not self.memory_skills_loaded:
                    self.memory_skills_loading = True
                if self.memory_skill_curator_enabled and not self.memory_skill_proposals_loaded:
                    self.memory_skill_proposals_loading = True
            yield
        user_id = await ensure_principal(self)
        if user_id is None:
            self.memory_skills_loading = False
            self.memory_skill_proposals_loading = False
            return
        await memory_section.ensure_tab_loaded(self, get_app_container(), user_id=user_id, tab=tab)

    @rx.event
    def set_memory_editor_path(self, value: str) -> None:
        """Обновить путь нового файла памяти в редакторе."""
        self.memory_editor_path = str(value or '')

    @rx.event
    def set_memory_editor_content(self, value: str) -> None:
        """Обновить содержимое файла памяти и его размер в байтах."""
        content = str(value or '')
        self.memory_editor_content = content
        self.memory_editor_size_bytes = len(content.encode('utf-8'))

    @rx.event
    def start_new_memory_file(self) -> None:
        """Открыть редактор нового файла памяти."""
        memory_section.start_new_file(self)

    @rx.event
    def cancel_memory_file_edit(self) -> None:
        """Закрыть черновик нового файла памяти."""
        memory_section.close_file_editor(self)

    @rx.event
    async def open_memory_file(self, path: str) -> None:
        """Открыть выбранный файл активной ревизии."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await memory_section.open_file(self, get_app_container(), user_id=user_id, path=path)

    @rx.event
    async def save_memory_file(self) -> AsyncIterator[None]:
        """Сохранить файл новой ревизией; конфликт просит обновить файл."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_saving or self.memory_file_conflict:
            return
        self.memory_saving = True
        try:
            yield
            await memory_section.save_file(self, get_app_container(), user_id=user_id)
        finally:
            self.memory_saving = False

    @rx.event
    async def refresh_memory_file(self) -> None:
        """Явно перечитать файл после конфликта версий."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await memory_section.refresh_file(self, get_app_container(), user_id=user_id)

    @rx.event
    async def delete_memory_file(self, path: str) -> AsyncIterator[None]:
        """Удалить файл памяти после подтверждения диалогом."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_deleting_path:
            return
        target = str(path or '').strip()
        self.memory_deleting_path = target
        try:
            yield
            await memory_section.delete_file(self, get_app_container(), user_id=user_id, path=target)
        finally:
            self.memory_deleting_path = ''

    @rx.event
    async def select_memory_revision(self, revision_id: str) -> None:
        """Выбрать ревизию и показать её diff относительно родителя."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await memory_section.select_revision(
            self,
            get_app_container(),
            user_id=user_id,
            revision_id=revision_id,
        )

    @rx.event
    async def restore_memory_revision(self, revision_id: str) -> AsyncIterator[None]:
        """Откатить память к выбранной ревизии новой ревизией."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_restoring:
            return
        self.memory_restoring = True
        try:
            yield
            await memory_section.restore_revision(
                self,
                get_app_container(),
                user_id=user_id,
                revision_id=revision_id,
            )
        finally:
            self.memory_restoring = False

    @rx.event
    async def discard_memory_inbox_item(self, inbox_id: str) -> AsyncIterator[None]:
        """Удалить предложение inbox без второго подтверждения."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_inbox_busy_id:
            return
        target = str(inbox_id or '').strip()
        self.memory_inbox_busy_id = target
        try:
            yield
            await memory_section.discard_inbox_item(
                self,
                get_app_container(),
                user_id=user_id,
                inbox_id=target,
            )
        finally:
            self.memory_inbox_busy_id = ''

    @rx.event
    def edit_memory_skill(self, skill_id: str) -> None:
        """Открыть форму редактирования скилла из списка."""
        memory_section.open_skill_form(self, skill_id)

    @rx.event
    def open_new_memory_skill(self) -> None:
        """Открыть пустую форму нового скилла."""
        memory_section.start_new_skill(self)

    @rx.event
    def cancel_memory_skill_form(self) -> None:
        """Закрыть форму скилла без сохранения."""
        memory_section.close_skill_form(self)

    @rx.event
    def set_memory_skill_name(self, value: str) -> None:
        """Обновить поле «Название» формы скилла."""
        self.memory_skill_name = str(value or '')

    @rx.event
    def set_memory_skill_description(self, value: str) -> None:
        """Обновить поле «Что делает» формы скилла."""
        self.memory_skill_description = str(value or '')

    @rx.event
    def set_memory_skill_when_to_use(self, value: str) -> None:
        """Обновить поле «Когда применять» формы скилла."""
        self.memory_skill_when_to_use = str(value or '')

    @rx.event
    def set_memory_skill_when_not_to_use(self, value: str) -> None:
        """Обновить поле «Когда не применять» формы скилла."""
        self.memory_skill_when_not_to_use = str(value or '')

    @rx.event
    def set_memory_skill_steps(self, value: str) -> None:
        """Обновить поле «Шаги» формы скилла."""
        self.memory_skill_steps = str(value or '')

    @rx.event
    def set_memory_skill_boundaries(self, value: str) -> None:
        """Обновить поле «Границы» формы скилла."""
        self.memory_skill_boundaries = str(value or '')

    @rx.event
    def set_memory_skill_verification(self, value: str) -> None:
        """Обновить поле «Проверка» формы скилла."""
        self.memory_skill_verification = str(value or '')

    @rx.event
    async def save_memory_skill(self) -> AsyncIterator[None]:
        """Сохранить скилл и обновить список."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_skill_saving:
            return
        self.memory_skill_saving = True
        try:
            yield
            await memory_section.save_skill(self, get_app_container(), user_id=user_id)
        finally:
            self.memory_skill_saving = False

    @rx.event
    async def delete_memory_skill(self, skill_id: str, revision: str) -> AsyncIterator[None]:
        """Удалить скилл после подтверждения диалогом."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_skill_deleting:
            return
        target = str(skill_id or '').strip()
        self.memory_skill_deleting = target
        try:
            yield
            await memory_section.delete_skill(
                self,
                get_app_container(),
                user_id=user_id,
                skill_id=target,
                revision=revision,
            )
        finally:
            self.memory_skill_deleting = ''

    @rx.event
    async def set_memory_read_paused(self, value: bool) -> None:
        """Сохранить паузу чтения памяти из `rx.switch` (новое состояние)."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await memory_section.set_controls(
            self,
            get_app_container(),
            user_id=user_id,
            read_paused=bool(value),
        )

    @rx.event
    async def set_memory_update_paused(self, value: bool) -> None:
        """Сохранить паузу актуализации памяти из `rx.switch` (новое состояние)."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await memory_section.set_controls(
            self,
            get_app_container(),
            user_id=user_id,
            update_paused=bool(value),
        )

    @rx.event
    async def request_memory_curation(self) -> AsyncIterator[None]:
        """Поставить задачу актуализации памяти в durable-очередь."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_curation_requesting:
            return
        container = get_app_container()
        self.memory_curation_requesting = True
        try:
            yield
            await memory_section.request_curation(self, container, user_id=user_id)
        finally:
            self.memory_curation_requesting = False

    @rx.event
    async def poll_memory_curation(self) -> None:
        """Опросить статус активной задачи куратора только на открытом разделе."""
        notify_runtime.sync_poll_state(self)
        await self._poll_curation_on_section()

    @rx.event(background=True)
    async def on_notify_wake(self) -> None:
        """Опросить кураторов по сигналу LISTEN/NOTIFY, если раздел открыт."""
        notify_runtime.sync_poll_state(self)
        await self._poll_curation_on_section()
        await self._poll_skill_curation_on_section()

    async def _poll_skill_curation_on_section(self) -> None:
        """Общая часть опроса куратора скиллов: чужой раздел выключает polling."""
        from src.ui_reflex.workspace.state import WorkspaceState  # noqa: PLC0415 - разрыв цикла импортов

        try:
            workspace: Any = await self.get_state(WorkspaceState)
        except Exception:  # noqa: BLE001 - вне event-контекста опрос не нужен
            return
        if str(getattr(workspace, 'section', '') or '') != 'memory':
            self.memory_skill_curation_polling = False
            return
        if not self.memory_skill_curation_polling:
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await skill_proposals_section.poll_skill_curation(self, get_app_container(), user_id=user_id)

    async def _poll_curation_on_section(self) -> None:
        """Общая часть опроса и пробуждения: чужой раздел выключает polling."""
        from src.ui_reflex.workspace.state import WorkspaceState  # noqa: PLC0415 - разрыв цикла импортов

        try:
            workspace: Any = await self.get_state(WorkspaceState)
        except Exception:  # noqa: BLE001 - вне event-контекста опрос не нужен
            return
        if str(getattr(workspace, 'section', '') or '') != 'memory':
            self.memory_curation_polling = False
            return
        if not self.memory_curation_polling:
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await memory_section.poll_curation(self, get_app_container(), user_id=user_id)

    @rx.event
    async def forget_all_memory(self) -> AsyncIterator[None]:
        """Очистить всю память после подтверждения диалогом."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_forgetting:
            return
        self.memory_forgetting = True
        try:
            yield
            await memory_section.forget_all(self, get_app_container(), user_id=user_id)
        finally:
            self.memory_forgetting = False

    @rx.event
    async def request_skill_curation(self) -> AsyncIterator[None]:
        """Поставить ручной анализ диалогов для куратора скиллов в durable-очередь."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_skill_curation_requesting:
            return
        container = get_app_container()
        self.memory_skill_curation_requesting = True
        try:
            yield
            await skill_proposals_section.request_skill_curation(self, container, user_id=user_id)
        finally:
            self.memory_skill_curation_requesting = False

    @rx.event
    async def poll_skill_curation(self) -> None:
        """Опросить статус задачи куратора скиллов только на открытом разделе."""
        notify_runtime.sync_poll_state(self)
        await self._poll_skill_curation_on_section()

    @rx.event
    async def select_memory_skill_proposal(self, proposal_id: str) -> None:
        """Загрузить детальное представление и diff предложения куратора скиллов."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        target = str(proposal_id or '').strip()
        if not target:
            return
        await skill_proposals_section.select_skill_proposal(
            self,
            get_app_container(),
            user_id=user_id,
            proposal_id=target,
        )

    @rx.event
    async def set_memory_skill_proposal_filter(self, value: str | list[str]) -> None:
        """Сменить фильтр статуса предложений куратора и перечитать список."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await skill_proposals_section.set_skill_proposal_filter(
            self,
            get_app_container(),
            user_id=user_id,
            value=value,
        )

    @rx.event
    async def retry_memory_skill_proposals(self) -> None:
        """Повторить чтение предложений куратора после ошибки."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await skill_proposals_section.load_skill_proposals(self, get_app_container(), user_id=user_id)

    @rx.event
    async def approve_memory_skill_proposal(self, proposal_id: str) -> AsyncIterator[None]:
        """Применить предложение куратора скиллов после явного клика."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_skill_proposals_busy_id or self.memory_skill_proposal_saving:
            return
        target = str(proposal_id or '').strip()
        if not target:
            return
        self.memory_skill_proposals_busy_id = target
        try:
            yield
            await skill_proposals_section.approve_skill_proposal(
                self,
                get_app_container(),
                user_id=user_id,
                proposal_id=target,
            )
        finally:
            self.memory_skill_proposals_busy_id = ''

    @rx.event
    async def reject_memory_skill_proposal(self, proposal_id: str) -> AsyncIterator[None]:
        """Отклонить предложение куратора скиллов после подтверждения."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_skill_proposals_busy_id or self.memory_skill_proposal_saving:
            return
        target = str(proposal_id or '').strip()
        if not target:
            return
        self.memory_skill_proposals_busy_id = target
        try:
            yield
            await skill_proposals_section.reject_skill_proposal(
                self,
                get_app_container(),
                user_id=user_id,
                proposal_id=target,
            )
        finally:
            self.memory_skill_proposals_busy_id = ''

    @rx.event
    async def rollback_memory_skill_proposal(self, proposal_id: str) -> AsyncIterator[None]:
        """Откатить применённое предложение куратора скиллов после подтверждения."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_skill_proposals_busy_id or self.memory_skill_proposal_saving:
            return
        target = str(proposal_id or '').strip()
        if not target:
            return
        self.memory_skill_proposals_busy_id = target
        try:
            yield
            await skill_proposals_section.rollback_skill_proposal(
                self,
                get_app_container(),
                user_id=user_id,
                proposal_id=target,
            )
        finally:
            self.memory_skill_proposals_busy_id = ''

    @rx.event
    def edit_memory_skill_proposal(self) -> None:
        """Открыть форму правки выбранного предложения куратора скиллов."""
        skill_proposals_section.open_proposal_edit(self)

    @rx.event
    def cancel_memory_skill_proposal_edit(self) -> None:
        """Закрыть форму правки предложения без сохранения."""
        skill_proposals_section.close_proposal_edit(self)

    @rx.event
    async def save_memory_skill_proposal_edit(self) -> AsyncIterator[None]:
        """Сохранить изменённые поля формы предложения через прикладной фасад."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        if self.memory_skill_proposal_saving or not self.memory_skill_proposal_editing:
            return
        self.memory_skill_proposal_saving = True
        try:
            yield
            await skill_proposals_section.save_proposal_edit(self, get_app_container(), user_id=user_id)
        finally:
            self.memory_skill_proposal_saving = False
