"""Состояние истории и ревью: запуски, разговоры, очередь и решения.

Read-модели строятся в `sections/history.py`; `RunsState` владеет данными
экранов «История» и «Проверка», а `WorkspaceState` остаётся оркестратором
маршрута: HITL-обработчики и переходы живут там, потому что пишут общий notice
и меняют текущий раздел.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.application.runs.queries import MAX_WORKSPACE_PAGE
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n import resolve
from src.ui_reflex.projection import (
    run_activity_view,
)
from src.ui_reflex.workspace.derivations import (
    active_runs as select_active_runs,
    filter_conversations,
    filter_review_items,
    finished_runs as select_finished_runs,
    fold_text,
)
from src.ui_reflex.workspace.sections.history import (
    CONVERSATIONS_WINDOW_MAX,
    RUNS_WINDOW_MAX,
    extend_conversations,
    extend_runs,
    has_more_conversations,
    has_more_runs,
    load_conversations,
    load_decisions,
    load_pending,
    load_runs,
    search_label,
    window_label,
)
from src.ui_reflex.workspace.support import ensure_principal

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ['RunsState']

_log = get_logger(__name__)

#: Ограничения чтения: не выгружаем весь журнал/историю в state.
QUEUE_LIMIT = 100
RUN_LIMIT = 100
CONVERSATION_LIMIT = 50


class RunsState(rx.State):
    """Запуски, разговоры и решения владельца: только JSON-примитивы."""

    #: Язык интерфейса из подтверждённой сессии — зеркало для read-моделей.
    locale: str = DEFAULT_LOCALE
    pending: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    #: Предложение, открытое по адресу `/review/<proposal_id>`; пусто — вся очередь.
    review_proposal_id: str = ''
    #: Предложение, по которому сервер отказал конфликтом версий: действия
    #: гаснут, пока экран не перечитан. Признак ставит реальный отказ, а не
    #: переключатель на клиенте.
    review_conflict: str = ''
    runs: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    research_overview: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    research_overview_failed: bool = False
    conversations: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    #: Поиск по названию разговора: поле раскрывается кнопкой с лупой.
    history_search_open: bool = False
    #: Поиск был свёрнут: запоздалое событие поля не должно вернуть фильтр.
    history_search_closed: bool = False
    history_query: str = ''
    #: Свёрнутый запрос для клиентской фильтрации: списки разговоров идут в
    #: дельте один раз, а совпадение считается по нормализованному полю строки.
    history_query_folded: str = ''
    runs_limit: int = RUN_LIMIT
    conversations_limit: int = CONVERSATION_LIMIT
    decisions: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    #: Идёт применение решения: повторный клик игнорируется, кнопки блокируются.
    deciding: bool = False
    #: Inline-форма отказа HITL с необязательной причиной.
    approval_reject_id: str = ''
    approval_reject_comment: str = ''
    approval_reject_error: str = ''
    run_activity: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    run_activity_for: str = ''
    has_run_activity: bool = False
    run_activity_notice: str = ''

    @rx.var
    def research_overview_count(self) -> int:
        """Число исследований в компактном окне, а не общий счётчик задач."""
        return len(self.research_overview)

    @rx.var
    def has_decisions(self) -> bool:
        """Есть ли история решений."""
        return bool(self.decisions)

    @rx.var
    def has_pending(self) -> bool:
        """Есть ли решения, ожидающие пользователя."""
        return bool(self.pending)

    @rx.var(backend=True)
    def review_items(self) -> list[dict[str, str]]:
        """Предложения для экрана проверки: адресованное или вся очередь.

        Список читается из уже загруженной очереди владельца, поэтому чужой
        идентификатор не расширяет доступ: его просто нет в `pending`.
        """
        return filter_review_items(self.pending, self.review_proposal_id)

    @rx.var
    def has_review_items(self) -> bool:
        """Есть ли что показывать на экране проверки."""
        return bool(self.review_items)

    @rx.var
    def review_decision(self) -> dict[str, str]:
        """Решение по адресованному предложению из истории владельца.

        Нужно для честного экрана «уже решено»: статус и разговор берутся из
        журнала решений, а не угадываются по отсутствию строки в очереди.
        """
        for item in self.decisions:
            if item['proposal_id'] == self.review_proposal_id:
                return item
        return {}

    @rx.var
    def has_review_decision(self) -> bool:
        """Найдено ли решение по адресованному предложению."""
        return bool(self.review_decision)

    @rx.var
    def review_resume_available(self) -> bool:
        """Нужно ли продолжить запуск после уже принятого решения.

        Признак приходит из истории запусков: `load_runs` строит его через
        `get_run_resume_plan_query`, когда все решения batch'а durable, а worker
        продолжение ещё не начал.
        """
        run_id = self.review_decision.get('run_id', '')
        if not run_id:
            return False
        return any(item['run_id'] == run_id and item['needs_resume'] == '1' for item in self.runs)

    @rx.var
    def pending_count(self) -> int:
        """Счётчик очереди: число в карточке не должно зависеть от рендера списка."""
        return len(self.pending)

    @rx.var
    def pending_truncated(self) -> bool:
        """Очередь упёрлась в окно чтения: это честный предел, а не вся очередь."""
        return len(self.pending) >= QUEUE_LIMIT

    @rx.var
    def pending_limit_label(self) -> str:
        """Подпись предела очереди: показывается только при упоре в окно."""
        if len(self.pending) < QUEUE_LIMIT:
            return ''
        return resolve('today.queue_limit', self.locale, count=len(self.pending))

    @rx.var
    def active_runs_count(self) -> int:
        """Сколько запусков выполняется прямо сейчас."""
        return len(self.active_runs)

    @rx.var
    def finished_runs_count(self) -> int:
        """Сколько последних результатов показано в карточке."""
        return len(self.finished_runs)

    @rx.var
    def has_runs(self) -> bool:
        """Есть ли запуски в истории."""
        return bool(self.runs)

    @rx.var
    def has_finished_runs(self) -> bool:
        """Есть ли терминальные запуски для блока результатов."""
        return any(item['is_active'] != '1' for item in self.runs)

    @rx.var
    def has_active_runs(self) -> bool:
        """Есть ли незавершённые запуски."""
        return any(item['is_active'] == '1' for item in self.runs)

    @rx.var
    def has_conversations(self) -> bool:
        """Есть ли сохранённые разговоры."""
        return bool(self.conversations)

    @rx.var(backend=True)
    def filtered_conversations(self) -> list[dict[str, str]]:
        """Разговоры, отфильтрованные по названию.

        Поиск идёт по уже загруженному окну списка: отдельного запроса в БД нет,
        поэтому «Показать ещё» расширяет область поиска, а не сужает её.
        """
        return filter_conversations(self.conversations, self.history_query)

    @rx.var
    def has_filtered_conversations(self) -> bool:
        """Есть ли что показать в текущем поиске."""
        return bool(self.filtered_conversations)

    @rx.var(backend=True)
    def active_runs(self) -> list[dict[str, str]]:
        """Запуски, которые ещё выполняются или ждут решения."""
        return select_active_runs(self.runs)

    @rx.var(backend=True)
    def finished_runs(self) -> list[dict[str, str]]:
        """Терминальные запуски для блока результатов."""
        return select_finished_runs(self.runs)

    @rx.var
    def has_more_runs(self) -> bool:
        """Есть ли смысл запросить более старые запуски."""
        return has_more_runs(self.runs_limit)

    @rx.var
    def has_more_conversations(self) -> bool:
        """Есть ли смысл запросить более старые разговоры."""
        return has_more_conversations(self.conversations_limit)

    @rx.var
    def conversations_window_label(self) -> str:
        """Окно списка; при поиске показываем, сколько нашлось."""
        if self.history_query.strip():
            return search_label(len(self.filtered_conversations), self.locale)
        return window_label(len(self.conversations), self.locale)

    @rx.var
    def runs_window_label(self) -> str:
        """Явно показать, что история ограничена окном, а не «вся»."""
        return window_label(len(self.runs), self.locale)

    @rx.event
    def toggle_history_search(self) -> None:
        """Раскрыть или свернуть поиск; при сворачивании запрос сбрасывается."""
        self.history_search_open = not self.history_search_open
        self.history_search_closed = not self.history_search_open
        if not self.history_search_open:
            self.history_query = ''
            self.history_query_folded = ''

    @rx.event
    def set_history_query(self, value: str) -> None:
        """Обновить строку поиска и её свёрнутую форму."""
        if self.history_search_closed:
            return
        self.history_query = value
        self.history_query_folded = fold_text(value)

    @rx.event
    async def load_more_runs(self) -> None:
        """Расширить окно истории запусков и перечитать его."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        self.runs_limit = extend_runs(has_more_runs(self.runs_limit), self.runs_limit, RUNS_WINDOW_MAX)
        await self._load_runs_data(get_app_container(), user_id=user_id, notify=await self._workspace_notify())

    @rx.event
    async def load_more_conversations(self) -> None:
        """Расширить окно списка разговоров."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        self.conversations_limit = extend_conversations(
            has_more_conversations(self.conversations_limit),
            self.conversations_limit,
            CONVERSATIONS_WINDOW_MAX,
        )
        await self._load_conversations_data(get_app_container(), user_id=user_id, notify=await self._workspace_notify())

    @rx.event
    async def toggle_run_activity(self, run_id: str) -> None:
        """Показать или скрыть полный след действий запуска."""
        if not run_id:
            return
        if self.run_activity_for == run_id:
            self._clear_run_activity()
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        self.run_activity_for = run_id
        try:
            snapshot = await get_app_container().get_run_snapshot_query.execute(
                run_id=run_id, actor_user_id=user_id, after_seq=-1, limit=MAX_WORKSPACE_PAGE
            )
        except Exception as exc:  # noqa: BLE001 - панель истории не должна ломать страницу
            self.run_activity = []
            self.has_run_activity = False
            self.run_activity_notice = resolve('workspace.run_activity.load_failed', self.locale)
            _log.warning(
                'reflex: журнал запуска не прочитан',
                extra={'run_id': run_id, 'error_type': type(exc).__name__},
            )
            return
        rows = run_activity_view(snapshot.events, locale=self.locale)
        self.run_activity = rows
        self.has_run_activity = bool(rows)
        self.run_activity_notice = '' if rows else resolve('workspace.run_activity.unavailable', self.locale)

    def _clear_run_activity(self) -> None:
        """Свернуть ленту действий."""
        self.run_activity = []
        self.run_activity_for = ''
        self.has_run_activity = False
        self.run_activity_notice = ''

    def reset_content(self) -> None:
        """Убрать историю и решения при смене/утрате principal."""
        self.locale = DEFAULT_LOCALE
        self.pending = []
        self.review_proposal_id = ''
        self.review_conflict = ''
        self.runs = []
        self.research_overview = []
        self.research_overview_failed = False
        self.conversations = []
        self.history_search_open = False
        self.history_search_closed = False
        self.history_query = ''
        self.history_query_folded = ''
        self.runs_limit = RUN_LIMIT
        self.conversations_limit = CONVERSATION_LIMIT
        self.decisions = []
        self.deciding = False
        self.clear_approval_forms()
        self._clear_run_activity()

    def clear_approval_forms(self) -> None:
        """Закрыть inline-форму отказа HITL и забыть её черновик."""
        self.approval_reject_id = ''
        self.approval_reject_comment = ''
        self.approval_reject_error = ''

    async def _load_pending_data(self, container: Any, *, user_id: str, notify: Callable[[str, str], None]) -> None:
        await load_pending(self, container, user_id=user_id, limit=QUEUE_LIMIT, notify=notify)

    async def _load_runs_data(self, container: Any, *, user_id: str, notify: Callable[[str, str], None]) -> None:
        await load_runs(self, container, user_id=user_id, notify=notify)

    async def _load_conversations_data(
        self, container: Any, *, user_id: str, notify: Callable[[str, str], None]
    ) -> None:
        await load_conversations(self, container, user_id=user_id, notify=notify)

    async def _load_decisions_data(self, container: Any, *, user_id: str) -> None:
        await load_decisions(self, container, user_id=user_id, limit=QUEUE_LIMIT)

    async def _workspace_notify(self) -> Callable[[str, str], None]:
        """Записать ошибку чтения в общий notice рабочей области."""
        from src.ui_reflex.workspace.state import WorkspaceState  # noqa: PLC0415 - разрыв цикла импортов

        try:
            workspace: Any = await self.get_state(WorkspaceState)
        except Exception:  # noqa: BLE001 - вне event-контекста (юнит-тесты)
            return self._noop_notify
        notify: Callable[[str, str], None] = workspace._set_notice
        return notify

    @staticmethod
    def _noop_notify(_text: str, _kind: str = 'error') -> None:
        """Фолбэк вне event-контекста: сообщать некуда."""
