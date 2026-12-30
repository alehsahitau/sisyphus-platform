"""Состояние секции «Автоматизации» в настройках.

Отдельный substate держит список триггеров владельца и поля диалога создания
или редактирования вне `WorkspaceState`. Каждый обработчик с обращением к
`container.trigger_service` проверяет подтверждённого principal через
`ensure_principal` и защищён флагом `automations_busy` от повторных нажатий.
"""

from __future__ import annotations

from collections.abc import AsyncIterator  # noqa: TC003 - Reflex резолвит аннотации обработчиков в рантайме

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.bootstrap import AppContainer, get_app_container
from src.ui_reflex.workspace.sections import automations as automations_section
from src.ui_reflex.workspace.sections._common import set_section_notice
from src.ui_reflex.workspace.support import ensure_principal

__all__ = ['AutomationsState']


def _pick_single(value: str | list[str]) -> str:
    """Нормализовать значение `rx.segmented_control` (строка или список)."""
    if isinstance(value, list):
        return str(value[0]) if value else ''
    return str(value)


class AutomationsState(rx.State):
    """Список автоматизаций владельца и состояние диалога создания/правки."""

    locale: str = DEFAULT_LOCALE
    automations: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    automations_unavailable: bool = False
    automations_load_failed: bool = False
    automations_limit_reached: bool = False
    automations_busy: bool = False
    automations_notice: str = ''
    automations_notice_kind: str = 'info'

    dialog_open: bool = False
    editing_trigger_id: str = ''
    form_name: str = ''
    form_kind: str = 'research_digest'
    form_digest_title: str = ''
    form_question_template: str = ''
    form_prompt_template: str = ''
    form_conversation_mode: str = 'dedicated'
    form_webhook_enabled: bool = False
    form_frequency_mode: str = 'daily'
    form_time_hhmm: str = '09:00'
    form_weekday: str = '1'
    form_interval_value: str = '1'
    form_interval_unit: str = 'hours'
    form_cron_expr: str = '0 9 * * *'
    form_event_type: str = 'run.completed_batch'
    form_timezone: str = 'UTC'
    form_max_runs_per_day: str = str(automations_section.DEFAULT_MAX_RUNS_PER_DAY)
    form_error: str = ''

    #: Поля существующего payload, сохраняемые при редактировании без потерь.
    _editing_agent_id: str = automations_section.DEFAULT_AGENT_ID
    _editing_skill_slugs: list[str] = []  # noqa: RUF012 - backend-only state Reflex
    _editing_event_extras: dict[str, int] = {}  # noqa: RUF012 - backend-only state Reflex

    @rx.var
    def has_automations(self) -> bool:
        """Есть хотя бы одна автоматизация."""
        return bool(self.automations)

    @rx.var
    def is_editing(self) -> bool:
        """Диалог открыт в режиме редактирования существующего триггера."""
        return bool(self.editing_trigger_id)

    @rx.var
    def is_digest_kind(self) -> bool:
        """Выбран тип `research_digest`."""
        return self.form_kind == 'research_digest'

    @rx.var
    def is_reminder_kind(self) -> bool:
        """Выбран тип `agent_prompt` (напоминание)."""
        return self.form_kind == 'agent_prompt'

    @rx.var
    def show_time_input(self) -> bool:
        """Для ежедневного, будничного и еженедельного пресета нужно время ЧЧ:ММ."""
        return self.form_frequency_mode in ('daily', 'weekdays', 'weekly')

    @rx.var
    def show_weekday_input(self) -> bool:
        """Для еженедельного пресета нужен выбор дня недели."""
        return self.form_frequency_mode == 'weekly'

    @rx.var
    def show_interval_input(self) -> bool:
        """Для интервала нужны число и единица."""
        return self.form_frequency_mode == 'interval'

    @rx.var
    def show_cron_input(self) -> bool:
        """Для произвольного cron нужно поле выражения."""
        return self.form_frequency_mode == 'cron'

    @rx.var
    def show_event_input(self) -> bool:
        """Для событийного триггера нужен выбор типа события."""
        return self.form_frequency_mode == 'event'

    @rx.var
    def can_create(self) -> bool:
        """Создание доступно, если сервис подключён, список загружен, предел не достигнут и нет операции."""
        return (
            not self.automations_unavailable
            and not self.automations_load_failed
            and not self.automations_limit_reached
            and not self.automations_busy
        )

    @rx.var
    def editing_webhook_path(self) -> str:
        """Точный путь входящего вебхука для редактируемого `agent_prompt`-триггера."""
        if self.editing_trigger_id and self.form_kind == 'agent_prompt' and self.form_webhook_enabled:
            return f'{automations_section.WEBHOOK_PATH_PREFIX}{self.editing_trigger_id}'
        return ''

    def _reset_form(self) -> None:
        """Сбросить поля диалога к безопасным значениям по умолчанию."""
        self.editing_trigger_id = ''
        self.form_name = ''
        self.form_kind = 'research_digest'
        self.form_digest_title = ''
        self.form_question_template = ''
        self.form_prompt_template = ''
        self.form_conversation_mode = 'dedicated'
        self.form_webhook_enabled = False
        self.form_frequency_mode = 'daily'
        self.form_time_hhmm = '09:00'
        self.form_weekday = '1'
        self.form_interval_value = '1'
        self.form_interval_unit = 'hours'
        self.form_cron_expr = '0 9 * * *'
        self.form_event_type = automations_section.SUPPORTED_EVENT_TYPES[0]
        self.form_timezone = 'UTC'
        self.form_max_runs_per_day = str(automations_section.DEFAULT_MAX_RUNS_PER_DAY)
        self.form_error = ''
        self._editing_agent_id = automations_section.DEFAULT_AGENT_ID
        self._editing_skill_slugs = []
        self._editing_event_extras = {}

    def clear_notice(self) -> None:
        """Сбросить локальное уведомление и закрыть диалог при уходе из настроек."""
        set_section_notice(self, 'automations', '', 'info')
        self.dialog_open = False
        self.form_error = ''

    def reset_content(self) -> None:
        """Очистить read-модели и форму при смене пользователя или выходе."""
        self.locale = DEFAULT_LOCALE
        self.automations = []
        self.automations_unavailable = False
        self.automations_load_failed = False
        self.automations_limit_reached = False
        self.automations_busy = False
        set_section_notice(self, 'automations', '', 'info')
        self.dialog_open = False
        self._reset_form()

    async def load_section_data(
        self,
        container: AppContainer,
        *,
        user_id: str,
        keep_notice: bool = False,
    ) -> None:
        """Прочитать автоматизации владельца при входе в настройки."""
        await automations_section.load_automations(
            self,
            container,
            user_id=user_id,
            keep_notice=keep_notice,
        )

    @rx.event
    def open_create_dialog(self) -> None:
        """Открыть диалог создания новой автоматизации."""
        if (
            self.automations_unavailable
            or self.automations_load_failed
            or self.automations_limit_reached
            or self.automations_busy
        ):
            return
        self._reset_form()
        self.dialog_open = True

    @rx.event
    def set_dialog_open(self, open_: bool) -> None:
        """Закрыть или открыть диалог формы (с защитой на время запроса)."""
        if self.automations_busy and not open_:
            return
        self.dialog_open = bool(open_)
        if not self.dialog_open:
            self.form_error = ''

    @rx.event
    def set_form_name(self, value: str) -> None:
        """Задать название автоматизации."""
        self.form_name = value

    @rx.event
    def set_form_kind(self, value: str | list[str]) -> None:
        """Выбрать вид новой автоматизации (`research_digest` или `agent_prompt`)."""
        if self.editing_trigger_id:
            return
        picked = _pick_single(value)
        if picked in automations_section.SUPPORTED_CREATE_KINDS:
            self.form_kind = picked
            if picked != 'agent_prompt':
                self.form_webhook_enabled = False

    @rx.event
    def set_form_digest_title(self, value: str) -> None:
        """Задать заголовок дайджеста исследования."""
        self.form_digest_title = value

    @rx.event
    def set_form_question_template(self, value: str) -> None:
        """Задать шаблон вопроса исследования."""
        self.form_question_template = value

    @rx.event
    def set_form_prompt_template(self, value: str) -> None:
        """Задать шаблон промпта напоминания."""
        self.form_prompt_template = value

    @rx.event
    def set_form_conversation_mode(self, value: str | list[str]) -> None:
        """Выбрать режим разговора для напоминания (`dedicated` или `new`)."""
        picked = _pick_single(value)
        if picked in ('dedicated', 'new'):
            self.form_conversation_mode = picked

    @rx.event
    def set_form_webhook_enabled(self, checked: bool) -> None:
        """Включить или выключить opt-in входящего вебхука для `agent_prompt`."""
        self.form_webhook_enabled = bool(checked) if self.form_kind == 'agent_prompt' else False

    @rx.event
    def set_form_frequency_mode(self, value: str | list[str]) -> None:
        """Выбрать пресет или тип расписания."""
        picked = _pick_single(value)
        if picked in automations_section.FREQUENCY_MODES:
            self.form_frequency_mode = picked

    @rx.event
    def set_form_time_hhmm(self, value: str) -> None:
        """Задать время ЧЧ:ММ для пресета расписания."""
        self.form_time_hhmm = value

    @rx.event
    def set_form_weekday(self, value: str | list[str]) -> None:
        """Выбрать день недели (0..6) для еженедельного пресета."""
        picked = _pick_single(value)
        if picked in automations_section.WEEKDAY_CODES:
            self.form_weekday = picked

    @rx.event
    def set_form_interval_value(self, value: str) -> None:
        """Задать числовое значение интервала."""
        self.form_interval_value = value

    @rx.event
    def set_form_interval_unit(self, value: str | list[str]) -> None:
        """Выбрать единицу интервала (`minutes`, `hours`, `days`)."""
        picked = _pick_single(value)
        if picked in automations_section.INTERVAL_UNITS:
            self.form_interval_unit = picked

    @rx.event
    def set_form_cron_expr(self, value: str) -> None:
        """Задать произвольное cron-выражение (5 полей)."""
        self.form_cron_expr = value

    @rx.event
    def set_form_event_type(self, value: str | list[str]) -> None:
        """Выбрать тип события для событийного триггера."""
        picked = _pick_single(value)
        if picked in automations_section.SUPPORTED_EVENT_TYPES:
            self.form_event_type = picked

    @rx.event
    def set_form_timezone(self, value: str) -> None:
        """Задать часовой пояс IANA."""
        self.form_timezone = value

    @rx.event
    def set_form_max_runs_per_day(self, value: str) -> None:
        """Задать дневной лимит запусков."""
        self.form_max_runs_per_day = value

    @rx.event
    async def open_edit_dialog(self, trigger_id: str) -> AsyncIterator[None]:
        """Загрузить триггер владельца и открыть диалог редактирования."""
        if self.automations_busy:
            return
        target = str(trigger_id or '').strip()
        if not target:
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        self.automations_busy = True
        yield
        try:
            container = get_app_container()
            await automations_section.open_edit_automation(
                self,
                container,
                user_id=user_id,
                trigger_id=target,
                reload=lambda: self.load_section_data(container, user_id=user_id, keep_notice=True),
            )
        finally:
            self.automations_busy = False

    @rx.event
    async def save_automation(self) -> AsyncIterator[None]:
        """Сохранить новую или редактируемую автоматизацию."""
        if self.automations_busy:
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        self.automations_busy = True
        yield
        try:
            container = get_app_container()
            await automations_section.save_automation(
                self,
                container,
                user_id=user_id,
                reload=lambda: self.load_section_data(container, user_id=user_id, keep_notice=True),
            )
        finally:
            self.automations_busy = False

    @rx.event
    async def toggle_automation(self, trigger_id: str, enabled: bool) -> AsyncIterator[None]:
        """Включить или поставить на паузу автоматизацию владельца."""
        if self.automations_busy:
            return
        target = str(trigger_id or '').strip()
        if not target:
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        self.automations_busy = True
        yield
        try:
            container = get_app_container()
            await automations_section.toggle_automation(
                self,
                container,
                user_id=user_id,
                trigger_id=target,
                enabled=bool(enabled),
                reload=lambda: self.load_section_data(container, user_id=user_id, keep_notice=True),
            )
        finally:
            self.automations_busy = False

    @rx.event
    async def delete_automation(self, trigger_id: str) -> AsyncIterator[None]:
        """Удалить автоматизацию владельца после подтверждения."""
        if self.automations_busy:
            return
        target = str(trigger_id or '').strip()
        if not target:
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        self.automations_busy = True
        yield
        try:
            container = get_app_container()
            await automations_section.delete_automation(
                self,
                container,
                user_id=user_id,
                trigger_id=target,
                reload=lambda: self.load_section_data(container, user_id=user_id, keep_notice=True),
            )
        finally:
            self.automations_busy = False
