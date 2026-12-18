"""Общая механика диалога: приём хода, журнал запуска, HITL и очередь.

`ConversationCore` — mixin Reflex (`mixin=True`): поля, computed vars и события
одного диалога, которые наследуют обычный чат (`ChatState`) и чат поддержки
(`SupportChatState`). Mixin не является самостоятельным состоянием: экземпляра
в дереве нет, а поля и обработчики копируются каждому наследнику. Поэтому два
диалога в одной сессии имеют независимые черновики, ленты и запуски.

Специфика маршрута, истории, ссылок на разговор и виджета живёт в наследниках:
база не знает, где рендерится диалог и куда уводить после хода.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import reflex as rx

from src.application.approvals.dto import approval_status_text
from src.application.errors import ApplicationError
from src.application.events import RunStatus, is_terminal_run_status
from src.application.identity.user_locale import DEFAULT_LOCALE, normalize_locale
from src.application.runs.lifecycle import CancelRunCommand
from src.application.runs.queue import _QUEUEABLE_STATUSES, EnqueueRunMessageCommand, RequestSteerCommand
from src.application.shared.dto import SubmitTurnCommand
from src.bootstrap import get_app_container
from src.infrastructure.config.reflex import ReflexSettings
from src.infrastructure.logging import get_logger
from src.ui_reflex.auth.routes import read_session_cookie
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.chat import (
    feedback as chat_feedback,
    follow as chat_follow,
    hitl as chat_hitl,
    models as chat_models,
    watch as chat_watch,
    watch_state as chat_watch_state,
)
from src.ui_reflex.chat.composer_actions import ComposerContextState
from src.ui_reflex.chat.follow import BUSY_STATUSES
from src.ui_reflex.chat.watch_state import AttachOutcome, merge_history_rows
from src.ui_reflex.chat.watcher import CONNECTED
from src.ui_reflex.i18n import resolve, translate_error
from src.ui_reflex.projection import STOP_STATUSES, ChatView, terminal_restore_notice

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.runs.dto import RunSnapshot, TerminalRun

_log = get_logger(__name__)

__all__ = ['BUSY_STATUSES', 'FOLLOW_POLICY', 'WATCH_POLICY', 'ConversationCore', 'merge_history_rows']

#: Политика сопровождения запуска: интервал, страница, stall, timeout и лимит ошибок.
FOLLOW_POLICY = ReflexSettings.load().follower

#: Политика наблюдения за открытым разговором: интервал state-endpoint и backoff.
WATCH_POLICY = ReflexSettings.load().watcher

#: Статусы, в которых сервер принимает сообщение в очередь запуска.
_QUEUEABLE_STATUS_VALUES: frozenset[str] = frozenset(status.value for status in _QUEUEABLE_STATUSES)


class ConversationCore(ComposerContextState, rx.State, mixin=True):
    """Один диалог: проекция ленты, приём хода, HITL, очередь и отмена."""

    #: Сообщения для оценок и очереди: backend-only, в браузер не уходит.
    #: Клиент рендерит `timeline`, иначе один текст уходил бы дважды.
    _messages: list[dict[str, str]] = []  # noqa: RUF012 - backend-переменная
    #: Журнальные квитанции HITL: переживают ходы и пересобирают timeline.
    _receipts: list[dict[str, str]] = []  # noqa: RUF012 - backend-переменная
    #: Сообщения, ждущие доставки в активный запуск (порядок очереди).
    outbox: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    #: Плоская лента сообщений и групп шагов: шаги идут перед ответом своего запуска.
    timeline: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    approvals: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    todos: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    status: str = 'idle'
    #: Язык интерфейса из сессии: нужен датам в шапке и истории разговоров.
    locale: str = DEFAULT_LOCALE
    notice: str = ''
    #: Тон сообщения: `error`, `success` или `info`. Заливку выбирает компонент.
    notice_kind: str = 'info'
    activity: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    #: Строки завершённых групп шагов по `run_id`: клиент рисует их в ленте.
    activity_groups: dict[str, list[dict[str, str]]] = {}  # noqa: RUF012 - class-level state Reflex
    activity_summary: str = ''
    activity_summary_short: str = ''
    activity_severity: str = 'idle'
    activity_announce: str = ''
    activity_hidden_count: int = 0
    has_activity: bool = False
    answer_caveat: str = ''
    draft: str = ''
    #: Модели для селектора: встроенные провайдеры + пользовательские.
    model_options: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    selected_model: str = ''
    #: Агент текущего разговора; пусто — серверный дефолт. Нужен, чтобы второй
    #: ход не уезжал в дефолтного агента и поддержка не смешивалась с
    #: основным разговором.
    selected_agent_id: str = ''
    #: Модель выбрана пользователем вручную — автопредвыбор её не перебивает.
    model_manual: bool = False
    selected_reasoning: str = 'auto'
    model_notice: str = ''
    #: Идёт применение решения HITL: кнопки блокируются, повторный клик игнорируется.
    deciding: bool = False

    _cursor: int = -1
    _run_id: str = ''
    _assistant_index: int = -1
    _following_run_id: str = ''
    _conversation_id: str = ''
    _thread_id: str = ''
    _activity_rows: list[dict[str, str]] = []  # noqa: RUF012 - backend-переменная
    _activity_calls: dict[str, dict[str, Any]] = {}  # noqa: RUF012 - backend-переменная
    #: Заголовки завершённых групп шагов: строки лежат в `activity_groups`.
    _step_groups: list[dict[str, str]] = []  # noqa: RUF012 - backend-переменная
    _principal_user_id: str = ''
    #: Opaque-токен из handshake-cookie; backend-only, в браузер не публикуется.
    _token: str = ''
    #: Ключ идемпотентности текущей попытки: переиспользуется при повторе доставки.
    _pending_turn_key: str = ''
    #: Транспортное состояние наблюдения: не заменяет серверный статус запуска.
    connection_status: str = CONNECTED
    #: Разговор, за которым следит активная задача watcher'а (`''` — не следит).
    _watch_conversation_id: str = ''
    #: Guard повторного запуска: разговор, за которым уже следит задача.
    _watching_conversation_id: str = ''
    #: Поколение наблюдения: смена разговора/маршрута отсекает запоздалые тики.
    _watch_generation: int = 0
    #: Последний обработанный `seq` истории.
    _watch_message_seq: int = -1
    #: Последний обработанный терминальный запуск.
    _watch_latest: str = ''
    #: Эпизоды наблюдения: `run_id` → статус на момент подключения.
    _watch_attached: dict[str, str] = {}  # noqa: RUF012 - backend-переменная
    #: Последний notice — «финал неизвестен»; снимается успешным attach.
    _detached_notice: bool = False

    @rx.var
    def is_busy(self) -> bool:
        """Идёт ли исполнение или ожидается решение (новый ход запрещён).

        Нужен живой `_run_id`: статус мог остаться от прошлого наблюдения, и
        тогда композер блокировался бы без реальной работы.
        """
        return bool(self._run_id) and self.status in BUSY_STATUSES

    @rx.var
    def has_approvals(self) -> bool:
        """Есть ли карточки, ожидающие решения."""
        return bool(self.approvals)

    @rx.var
    def has_todos(self) -> bool:
        """Есть ли план задачи для показа."""
        return bool(self.todos)

    @rx.var
    def has_outbox(self) -> bool:
        """Есть ли сообщения, ждущие доставки."""
        return bool(self.outbox)

    @rx.var
    def has_messages(self) -> bool:
        """Есть ли в ленте хотя бы одно сообщение пользователя или ассистента."""
        return bool(self._messages)

    @rx.var
    def is_welcome(self) -> bool:
        """Показывать ли стартовый экран: пустой разговор без активности и HITL."""
        return not self._messages and not self.activity and not self.approvals and self.status == 'idle'

    @rx.var
    def can_cancel(self) -> bool:
        """Можно ли отменить текущий запуск."""
        return bool(self._run_id) and self.status in BUSY_STATUSES

    @rx.var
    def can_steer(self) -> bool:
        """Можно ли доставить очередь сейчас.

        Сервер прерывает ход только у `running`: на паузе HITL сначала
        принимается решение, иначе очередь молча обошла бы подтверждение.
        """
        return bool(self._run_id) and self.status == RunStatus.RUNNING.value

    @rx.var
    def can_queue(self) -> bool:
        """Принимает ли запуск сообщение в очередь.

        Набор статусов совпадает с серверным: `accepted` ещё не исполняется,
        поэтому ввод не превращается в обещание очереди.
        """
        return bool(self._run_id) and self.status in _QUEUEABLE_STATUS_VALUES

    @rx.var
    def outbox_hint(self) -> str:
        """Подсказка вместо кнопки доставки, когда доставить нельзя.

        Пауза HITL ждёт решения, а завершённый запуск очередь уже не получит:
        одно и то же обещание для обоих случаев было бы ложью.
        """
        key = 'chat.outbox.paused_hint'
        if self.status != RunStatus.AWAITING_DECISION.value:
            key = 'chat.outbox.undelivered_hint'
        return resolve(key, self.locale)

    @rx.var
    def status_label(self) -> str:
        """Человекочитаемый статус."""
        from src.ui_reflex.projection import run_status_label  # noqa: PLC0415 - проекция без цикла состояния

        return run_status_label(self.status, self.locale)

    @rx.var
    def activity_hidden_label(self) -> str:
        """Сколько строк сверх лимита: подпись на языке интерфейса."""
        if self.activity_hidden_count <= 0:
            return ''
        return resolve('chat.activity.hidden', self.locale, count=self.activity_hidden_count)

    @rx.var
    def model_labels(self) -> list[str]:
        """Подписи моделей для селектора (Radix принимает только строки)."""
        return chat_models.model_labels(self.model_options)

    @rx.var
    def selected_model_label(self) -> str:
        """Подпись выбранной модели для контролируемого селектора."""
        return chat_models.selected_model_label(self.model_options, self.selected_model)

    @rx.event
    def set_draft(self, value: str) -> None:
        """Обновить черновик (явный сеттер: в 0.11.0 неявных нет)."""
        self.draft = value

    @rx.event
    def set_selected_model(self, value: str) -> None:
        """Выбрать модель для следующих запусков."""
        chat_models.set_selected_model(self, value)

    @rx.event
    def select_model_label(self, label: str) -> None:
        """Выбрать модель по подписи из Radix-селектора."""
        chat_models.select_model_by_label(self, label)

    @rx.event
    def set_selected_reasoning(self, value: str) -> None:
        """Выбрать уровень reasoning для следующих запусков."""
        chat_models.select_reasoning(self, value)

    async def _llm_secrets(self) -> dict[str, str] | None:
        """Ключ выбранного пользовательского провайдера на время запуска."""
        from src.ui_reflex.workspace.llm_state import LlmSettingsState  # noqa: PLC0415 - разрыв цикла импортов

        try:
            llm = await self.get_state(LlmSettingsState)
        except Exception:  # noqa: BLE001 - вне event-контекста (юнит-тесты)
            return None
        return await llm._selected_secret()

    async def _run_secrets(self, container: Any, *, user_id: str) -> dict[str, str] | None:
        """Объединить кратковременные ключи MCP и выбранного LLM-провайдера."""
        merged: dict[str, str] = {}
        for part in (await self._mcp_secrets(container, user_id=user_id), await self._llm_secrets()):
            if part:
                merged.update(part)
        return merged or None

    @rx.event
    async def send(  # noqa: C901, PLR0911, PLR0915 - ветки очередь/новый ход
        self, form_data: dict[str, str] | None = None
    ) -> Any:
        """Принять ход durable-запуском и начать чтение журнала."""
        prompt = str((form_data or {}).get('prompt') or self.draft).strip()
        if not prompt:
            return
        user_id = await self._principal()
        if user_id is None:
            self._notify(resolve('chat.notice.auth_required', self.locale), 'error')
            return
        self._principal_user_id = user_id
        if self.status in _QUEUEABLE_STATUS_VALUES:
            # Чат не блокируем: сообщение встаёт в durable-очередь запуска.
            await self._enqueue_message(prompt, user_id)
            return
        if self.status == RunStatus.ACCEPTED.value:
            # Запуск принят, но ещё не исполняется: серверная очередь его не примет.
            self._notify(resolve('chat.notice.accepted_wait', self.locale), 'info')
            return
        try:
            container = get_app_container()
            await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        except Exception as exc:  # noqa: BLE001 - широкий перехват на границе адаптера
            _log.warning('reflex: рантайм не готов', extra={'error_type': type(exc).__name__})
            self._notify(resolve('chat.notice.runtime_not_ready', self.locale), 'error')
            return
        status = await container.get_runtime_status_query.execute()
        if status.execution_mode != 'worker':
            from src.ui_reflex.workspace.sections.errors import execution_unavailable_notice  # noqa: PLC0415 - без цикла

            self._notify(execution_unavailable_notice(status.fallback_reason, self.locale), 'error')
            return
        self._ensure_conversation()
        if not self._pending_turn_key:
            # Параллельная доставка того же события получает тот же run: ключ
            # живёт только до конца попытки и не переживает её отказ.
            self._pending_turn_key = f'{self._conversation_id}:{uuid4().hex}'
        try:
            modes = self._turn_modes()
            command = SubmitTurnCommand(
                user_id=user_id,
                user_role=await self._principal_role(),
                conversation_id=self._conversation_id,
                thread_id=self._thread_id,
                prompt=prompt,
                idempotency_key=self._pending_turn_key,
                modes=modes or None,
                session_agent_id=self.selected_agent_id or None,
                run_secrets=await self._run_secrets(container, user_id=user_id),
            )
            record = await container.accept_turn_use_case.execute(command)
        except ApplicationError as exc:
            _log.error(
                'reflex: ход отклонён прикладной ошибкой',
                extra={
                    'user_id': user_id,
                    'conversation_id': self._conversation_id,
                    'code': exc.code,
                    'error_type': type(exc).__name__,
                },
            )
            if exc.code == 'busy':
                # После detach ввод свободен, но серверный запуск всё ещё
                # владеет Q1: «разговор занят» честнее общего отказа.
                self._notify(resolve('chat.notice.conversation_busy', self.locale), 'info')
                return
            self._notify(translate_error(exc.code, self.locale, message=exc.message), 'error')
            return
        except Exception as exc:  # noqa: BLE001 - широкий перехват на границе адаптера
            _log.error(
                'reflex: ход не принят',
                extra={
                    'user_id': user_id,
                    'conversation_id': self._conversation_id,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            self._notify(resolve('chat.notice.send_failed', self.locale), 'error')
            return
        finally:
            # Отказ не закрепляет ключ: следующий ход с новым текстом иначе
            # получил бы 409 «другой запрос с тем же ключом».
            self._pending_turn_key = ''
        view = self._view()
        view.start_turn(prompt, run_id=record.run_id)
        self._sync(view)
        # Новый запуск этого клиента снова подтверждает наблюдение.
        self.connection_status = CONNECTED
        self._detached_notice = False
        self.draft = ''
        await self._after_turn_accepted(container, user_id=user_id)
        _log.info('reflex: ход принят', extra={'run_id': record.run_id})
        yield type(self).follow_run
        redirect = self._post_turn_redirect(self._conversation_id)
        if redirect is not None:
            # Адрес разговора фиксируется после принятия хода: reload во время
            # запуска возвращает в ту же ленту, а не в пустой композер.
            yield redirect

    async def _after_turn_accepted(self, container: Any, *, user_id: str) -> None:  # noqa: ARG002 - переопределяют наследники
        """Хук после принятия хода; база ничего не догружает."""
        return

    def _post_turn_redirect(self, conversation_id: str) -> Any:  # noqa: ARG002 - переопределяют наследники
        """Куда увести после хода; база не меняет адрес."""
        return None

    @rx.event
    async def decide(self, proposal_id: str, decision: str) -> Any:
        """Применить решение HITL и (когда batch решён) возобновить граф."""
        if self.deciding:
            # Повторный клик по карточке не должен отправлять второе решение.
            return
        self.deciding = True
        try:
            async for event in self._decide_impl(proposal_id, decision):
                yield event
        finally:
            self.deciding = False

    async def _decide_impl(self, proposal_id: str, decision: str) -> Any:
        """Тело решения: вынесено, чтобы флаг `deciding` снимался всегда."""
        user_id = await self._principal()
        if user_id is None:
            self._notify(resolve('chat.notice.auth_required', self.locale), 'error')
            return
        container = get_app_container()
        result = await chat_hitl.apply_decision(
            self,
            container,
            user_id=user_id,
            proposal_id=proposal_id,
            decision=decision,
            locale=self.locale,
        )
        if result is None:
            return
        reply = approval_status_text(
            str(getattr(result, 'status_message', '') or ''),
            getattr(result, 'status_params', None),
            pending=not result.resume_decisions,
            locale=self.locale,
        )
        view = self._view()
        view.remove_approval(proposal_id)
        view.notice = reply
        view.notice_kind = 'success'
        self._sync(view)
        if not result.resume_decisions:
            return
        resumed = await chat_hitl.resume_after_decision(
            self,
            container,
            user_id=user_id,
            proposal=result.proposal,
            decisions=result.resume_decisions,
            reply=reply,
            run_secrets=await self._run_secrets(container, user_id=user_id),
            locale=self.locale,
        )
        if not resumed:
            return
        view = self._view()
        view.run_id = result.proposal.run_id
        view.status = RunStatus.ACCEPTED.value
        self._sync(view)
        # Продолжение решения — живой поток: «нет связи» больше не правда.
        self.connection_status = CONNECTED
        self._detached_notice = False
        yield type(self).follow_run
        redirect = self._post_turn_redirect(str(result.proposal.conversation_id or self._conversation_id))
        if redirect is not None:
            # Решение HITL оставляет пользователя в разговоре, где живёт запуск.
            yield redirect

    @rx.event
    async def cancel_run(self) -> None:
        """Durable-отмена активного запуска."""
        user_id = await self._principal()
        if user_id is None:
            self._notify(resolve('chat.notice.auth_required', self.locale), 'error')
            return
        run_id = self._run_id or await self._recover_active_run_id(user_id)
        if not run_id:
            # Кнопка могла остаться от прошлого рендера: молчание выглядит как
            # сломанная кнопка, поэтому причина видна и пользователю, и в логе.
            _log.warning(
                'reflex: отмена без активного запуска',
                extra={'user_id': user_id, 'conversation_id': self._conversation_id},
            )
            self._notify(resolve('chat.notice.cancel_unavailable', self.locale), 'info')
            return
        try:
            record = await get_app_container().cancel_run_use_case.execute(
                CancelRunCommand(actor_user_id=user_id, run_id=run_id)
            )
        except ApplicationError as exc:
            _log.error(
                'reflex: отмена запуска отклонена',
                extra={'user_id': user_id, 'run_id': run_id, 'code': exc.code},
            )
            self._notify(translate_error(exc.code, self.locale, message=exc.message), 'error')
            return
        except Exception as exc:  # noqa: BLE001 - широкий перехват на границе адаптера
            _log.error(
                'reflex: отмена не выполнена',
                extra={'run_id': run_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            self._notify(resolve('chat.notice.cancel_failed', self.locale), 'error')
            return
        _log.info(
            'reflex: отмена запуска обработана',
            extra={
                'run_id': run_id,
                'status': record.status.value,
                'cancel_requested': getattr(record, 'cancel_requested_at', None) is not None,
            },
        )
        if record.status is RunStatus.CANCELLED:
            view = self._view()
            view.status = RunStatus.CANCELLED.value
            view.notice = resolve('chat.notice.cancelled', self.locale)
            view.run_id = ''
            view.approvals = []
            self._sync(view)
            return
        self._notify(resolve('chat.notice.cancel_requested', self.locale), 'info')

    async def _enqueue_message(self, prompt: str, user_id: str) -> None:
        """Поставить сообщение в очередь активного запуска.

        Текст сразу попадает в историю и в outbox, а в граф — на ближайшем
        вызове модели или по кнопке «Отправить сейчас».
        """
        run_id = self._run_id or await self._recover_active_run_id(user_id)
        if not run_id:
            self._notify(resolve('chat.notice.queue_unavailable', self.locale), 'error')
            return
        try:
            message = await get_app_container().enqueue_run_message_use_case.execute(
                EnqueueRunMessageCommand(
                    user_id=user_id,
                    run_id=run_id,
                    content=prompt,
                    idempotency_key=f'{run_id}:{uuid4().hex}',
                )
            )
        except ApplicationError as exc:
            _log.warning(
                'reflex: сообщение не поставлено в очередь',
                extra={'run_id': run_id, 'code': exc.code},
            )
            self._notify(translate_error(exc.code, self.locale, message=exc.message), 'error')
            return
        self.outbox = [*self.outbox, {'message_id': message.message_id, 'text': message.content}]
        # Сообщение встаёт перед ответом текущего запуска: история хранит
        # [вопрос, уточнение, ответ], и живая лента не должна расходиться с ней.
        insert_at = self._queue_insert_index(run_id)
        self._messages = [
            *self._messages[:insert_at],
            {'role': 'user', 'text': message.content, 'caveat': '', 'run_id': run_id, 'rating': '0'},
            *self._messages[insert_at:],
        ]
        if 0 <= self._assistant_index >= insert_at:
            self._assistant_index += 1
        self.timeline = [dict(item) for item in self._view().timeline]
        self.draft = ''
        self._notify(resolve('chat.notice.queued', self.locale), 'info')

    def _queue_insert_index(self, run_id: str) -> int:
        """Место сообщения очереди: перед пузырём ассистента текущего запуска.

        Пока ответ потоковый, на него указывает `assistant_index`; на паузе
        HITL он сброшен, и ответ находится по `run_id`. Без этого сообщение
        очереди оказывалось бы после ответа, на который оно влияет.
        """
        if 0 <= self._assistant_index < len(self._messages):
            return self._assistant_index
        for index, message in enumerate(self._messages):
            if message.get('role') == 'assistant' and message.get('run_id') == run_id:
                return index
        return len(self._messages)

    @rx.event
    async def deliver_queued_now(self) -> None:
        """Попросить worker прервать ход и влить очередь."""
        user_id = await self._principal()
        if user_id is None:
            self._notify(resolve('chat.notice.auth_required', self.locale), 'error')
            return
        run_id = self._run_id or await self._recover_active_run_id(user_id)
        if not run_id:
            self._notify(resolve('chat.notice.queue_unavailable', self.locale), 'error')
            return
        try:
            steered = await get_app_container().request_steer_use_case.execute(
                RequestSteerCommand(user_id=user_id, run_id=run_id)
            )
        except ApplicationError as exc:
            _log.warning(
                'reflex: немедленная доставка отклонена',
                extra={'run_id': run_id, 'code': exc.code},
            )
            self._notify(translate_error(exc.code, self.locale, message=exc.message), 'error')
            return
        if not steered:
            # Сервер не подтвердил прерывание (уже не running): очередь остаётся,
            # иначе пользователь потерял бы текст, который не дошёл до графа.
            _log.warning('reflex: немедленная доставка не подтверждена', extra={'run_id': run_id})
            self._notify(resolve('chat.notice.steer_unavailable', self.locale), 'info')
            return
        self.outbox = []
        self._notify(resolve('chat.notice.steer_requested', self.locale), 'info')

    async def _load_outbox(self, user_id: str) -> None:
        """Перечитать очередь запуска (reload, смена вкладки)."""
        if not self._run_id:
            self.outbox = []
            return
        try:
            pending = await get_app_container().list_run_queue_query.execute(
                run_id=self._run_id,
                actor_user_id=user_id,
            )
        except ApplicationError:
            self.outbox = []
            return
        self.outbox = [{'message_id': item.message_id, 'text': item.content} for item in pending]

    async def _recover_active_run_id(self, user_id: str) -> str:
        """Найти активный запуск разговора, если state потерял `run_id`.

        `run_id` живёт только в памяти сессии: после reload, смены разговора или
        гонки с рендером кнопка «Стоп» осталась бы без адресата. Сервер — источник
        истины, поэтому активный запуск ищется по разговору.
        """
        conversation_id = self._conversation_id
        if not conversation_id:
            return ''
        try:
            snapshot = await get_app_container().get_active_run_query.execute(
                conversation_id=conversation_id,
                actor_user_id=user_id,
            )
        except ApplicationError as exc:
            _log.warning(
                'reflex: активный запуск не найден',
                extra={'user_id': user_id, 'code': exc.code},
            )
            return ''
        return snapshot.run.run_id if snapshot is not None else ''

    @rx.event(background=True)
    async def follow_run(self) -> None:
        """Читать журнал запуска через `RunFollower` (policy вынесена и покрыта тестами)."""
        await chat_follow.follow_run(self, policy=FOLLOW_POLICY)

    @rx.event(background=True)
    async def watch_conversation(self) -> None:
        """Следить за открытым разговором через state-endpoint (пока follower молчит)."""
        await chat_watch.watch_conversation(self, policy=WATCH_POLICY, follower_policy=FOLLOW_POLICY)

    async def _mcp_secrets(self, container: Any, *, user_id: str) -> dict[str, str] | None:
        """Токены активных MCP-серверов с включёнными инструментами.

        Правило общее с HITL-resume workspace: выключенный сервер и сервер без
        разрешённых инструментов токен не получает. Импорт локальный, чтобы
        `workspace` мог импортировать состояния без цикла.
        """
        from src.ui_reflex.workspace.mcp_state import McpState  # noqa: PLC0415 - разрыв цикла импортов

        try:
            mcp: Any = await self.get_state(McpState)
        except Exception as exc:  # noqa: BLE001 - вне event-контекста (юнит-тесты) ключей нет
            _log.debug('reflex: MCP-ключи недоступны', extra={'error_type': type(exc).__name__})
            return None
        tokens = await mcp._enabled_secrets_for_run(container, user_id=user_id)
        return tokens or None

    async def _principal(self) -> str | None:
        """Вернуть user_id только для сессии, подтверждённой на сервере."""
        principal: Any = await self.get_state(PrincipalState)
        user_id = str(await principal.ensure_valid() or '')
        self.locale = normalize_locale(str(getattr(principal, 'locale', '') or DEFAULT_LOCALE))
        return user_id or None

    def _session_token(self) -> str:
        """Opaque-токен из HttpOnly-cookie текущего handshake (для polling-порта)."""
        return read_session_cookie(self.router.headers.cookie)

    async def _principal_role(self) -> str:
        """Роль из проверенной сессии для серверного ACL выбора агента.

        Вне event-контекста (юнит-тесты) состояние недоступно — тогда безопасный
        дефолт `user`, а не заявка на повышенные права.
        """
        try:
            principal: Any = await self.get_state(PrincipalState)
        except Exception:  # noqa: BLE001 - вне event-контекста роли нет
            return 'user'
        return str(getattr(principal, '_role', '') or 'user')

    @rx.event
    def reset_after_auth(self) -> None:
        """Очистить данные чата при смене пользователя."""
        self._reset_after_auth()

    def _reset_after_auth(self) -> None:
        """Сбросить проекцию и черновик без обращения к серверу."""
        self._reset_view()
        self.locale = DEFAULT_LOCALE
        self.draft = ''
        self.model_options = []
        self.selected_model = ''
        self.model_notice = ''

    def _ensure_conversation(self) -> None:
        """Создать идентификаторы разговора при первом ходе."""
        if not self._conversation_id:
            self._conversation_id = uuid4().hex
            self._thread_id = self._conversation_id

    def _turn_modes(self) -> dict[str, str]:
        """Собрать `modes` хода: агент разговора, выбранная модель и reasoning.

        Агент передаётся всегда, когда известен: иначе второй ход в разговоре
        поддержки ушёл бы в дефолтного агента, потому что серверный выбор не
        хранит агента разговора между запросами. Reasoning уходит независимо от
        модели: иначе выбор глубины при дефолтной модели терялся.
        """
        modes: dict[str, str] = {}
        if self.selected_agent_id:
            modes['agent'] = self.selected_agent_id
        if self.selected_model:
            modes['model'] = self.selected_model
        if self.selected_reasoning:
            modes['reasoning'] = self.selected_reasoning
        return modes

    async def _cards_for_events(
        self, container: Any, *, user_id: str, events: Sequence[Any]
    ) -> dict[str, dict[str, str]]:
        """Загрузить карточки HITL для событий страницы; сбой не рвёт чат."""
        return await chat_watch_state.cards_for_events(self, container, user_id=user_id, events=events)

    async def _reload_history_messages(self, container: Any, *, user_id: str) -> bool:
        """Перечитать историю и слить её с уже показанной лентой."""
        return await chat_watch_state.reload_history_messages(self, container, user_id=user_id)

    async def _sync_pending_cards(self, container: Any, *, user_id: str, pending_ids: Sequence[str]) -> None:
        """Привести набор карточек HITL к серверному `pending_proposal_ids`."""
        await chat_watch_state.sync_pending_cards(self, container, user_id=user_id, pending_ids=pending_ids)

    def _restart_stream(self, run_id: str) -> None:
        """Сбросить потоковый слой, не трогая историю и карточки."""
        chat_watch_state.restart_stream(self, run_id)

    def _resume_stream(self, run_id: str, status: str) -> None:
        """Продолжить поток того же запуска, сохранив курсор и текст."""
        chat_watch_state.resume_stream(self, run_id, status)

    async def _watch_attach_run(self, container: Any, *, user_id: str, run_id: str) -> AttachOutcome:
        """Подключиться к запуску, о котором узнал watcher."""
        return await chat_watch_state.attach_run(self, container, user_id=user_id, run_id=run_id)

    async def _watch_restore_terminal(self, container: Any, *, user_id: str) -> bool:
        """Восстановить терминальный исход после исчезновения активного запуска."""
        return await chat_watch_state.restore_terminal(self, container, user_id=user_id)

    def _stop_watcher(self) -> None:
        """Остановить наблюдение за разговором и забыть его эпизод."""
        chat_watch_state.stop_watcher(self)

    async def _read_run_state(self, container: Any, *, user_id: str) -> Any:
        """Прочитать состояние запуска разговора; `None` — если чтение сорвалось.

        Отказ чтения уже показан пользователю notice'ом: чат остаётся открытым,
        но не выдумывает статус и не запускает follower.
        """
        try:
            state: Any = await container.get_conversation_run_query.execute(
                conversation_id=self._conversation_id,
                actor_user_id=user_id,
            )
            return state
        except ApplicationError as exc:
            _log.warning(
                'reflex: состояние запуска не прочитано',
                extra={'conversation_id': self._conversation_id, 'code': exc.code},
            )
            self._notify(translate_error(exc.code, self.locale, message=exc.message), 'error')
            return None
        except Exception as exc:  # noqa: BLE001 - широкий перехват на границе адаптера
            _log.error(
                'reflex: чтение состояния запуска сорвалось',
                extra={'conversation_id': self._conversation_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return None

    def _apply_snapshot(self, snapshot: RunSnapshot, cards: dict[str, dict[str, str]]) -> None:
        """Показать снимок журнала: терминальный — из истории, активный — replay.

        Терминальный запуск уже целиком лежит в `app.messages`: повторное
        применение событий добавило бы второй пузырь и сбросило оценку.
        """
        if snapshot.run.status.value in STOP_STATUSES:
            self.status = snapshot.run.status.value
            self._run_id = snapshot.run.run_id
            self._cursor = snapshot.next_seq
            self._sync(self._view())
            return
        ratings_by_run = {str(item['run_id']): str(item['rating']) for item in self._messages if item.get('run_id')}
        view = self._view()
        # Запуск известен до replay: дельты и строки действий получают его id и
        # остаются привязанными к своему ответу в плоской ленте.
        view.run_id = snapshot.run.run_id
        # Снимок активного запуска — серверный факт: без сброса терминальный
        # статус прошлого хода остановил бы только что подключённый follower
        # на пустой первой странице журнала.
        view.status = snapshot.run.status.value
        for record in snapshot.events:
            view.apply(seq=record.seq, kind=record.kind, payload=dict(record.payload), proposals=cards)
        for message in view.messages:
            run_id = str(message.get('run_id') or '')
            if message.get('rating') in {'', '0'} and ratings_by_run.get(run_id):
                message['rating'] = ratings_by_run[run_id]
        if not view.is_stopped:
            view.status = snapshot.run.status.value
        view.cursor = snapshot.next_seq
        self._sync(view)

    def _restore_terminal(self, terminal: TerminalRun) -> None:
        """Вернуть исход разговора из durable-записей после reload.

        Статус читается из `app.runs`, причина — из кода payload `run.terminal`
        или кода записи запуска; сырой серверный текст не показывается. Ответ не
        переигрывается: он уже в `app.messages` с оговоркой. Статус не
        «улучшается»: `failed`/`cancelled`/`degraded` остаются собой.
        """
        run = terminal.run
        payload: dict[str, Any] = dict(terminal.event.payload) if terminal.event is not None else {}
        self.status = run.status.value
        self._run_id = run.run_id
        # Терминальный запуск не имеет ожидающих решений: карточка, решённая
        # другим клиентом, не должна остаться кликабельной.
        self.approvals = []
        text, kind = terminal_restore_notice(
            self.status, payload, run.error_code or '', run.error_message or '', self.locale
        )
        if text:
            self._notify(text, kind)
        self._sync(self._view())

    @rx.event
    async def rate_message(self, run_id: str, rating: str) -> None:
        """Поставить или снять оценку ответа; повторный клик снимает её."""
        user_id = await self._principal()
        if user_id is None:
            self._notify(resolve('chat.notice.auth_required', self.locale), 'error')
            return
        if not self._conversation_id or not run_id:
            return
        await chat_feedback.rate_message(
            self,
            get_app_container(),
            user_id=user_id,
            conversation_id=self._conversation_id,
            run_id=run_id,
            rating=rating,
            locale=self.locale,
        )
        # Лента — источник рендера, а оценка меняет только backend-ленту:
        # без пересборки кнопка осталась бы в прежнем состоянии.
        self.timeline = [dict(item) for item in self._view().timeline]

    async def _refresh_history(self, container: Any, *, user_id: str) -> None:  # noqa: ARG002 - переопределяет ChatState
        """Обновить список разговоров после финала; у базы списка нет."""
        return

    def _view(self) -> ChatView:
        """Собрать проекцию из текущих state-переменных."""
        groups = [
            {**header, 'rows': [dict(row) for row in self.activity_groups.get(header['run_id'], [])]}
            for header in self._step_groups
        ]
        return ChatView(
            messages=[dict(item) for item in self._messages],
            approvals=[dict(item) for item in self.approvals],
            todos=[dict(item) for item in self.todos],
            status=self.status,
            notice=self.notice,
            notice_kind=self.notice_kind,
            locale=self.locale,
            activity=[dict(item) for item in self.activity],
            activity_summary=self.activity_summary,
            activity_summary_short=self.activity_summary_short,
            activity_severity=self.activity_severity,
            activity_announce=self.activity_announce,
            activity_hidden_count=self.activity_hidden_count,
            answer_caveat=self.answer_caveat,
            receipts=[dict(item) for item in self._receipts],
            _activity_rows=[dict(item) for item in self._activity_rows],
            _activity_calls={key: dict(value) for key, value in self._activity_calls.items()},
            _archived_groups=groups,
            cursor=self._cursor,
            run_id=self._run_id,
            assistant_index=self._assistant_index,
            logger=_log,
        )

    def _sync(self, view: ChatView) -> None:
        """Опубликовать проекцию в публичные state-переменные.

        Присваивание помечает переменную изменённой и отправляет дельту клиенту,
        поэтому значения сравниваются: холостой опрос не должен гнать весь чат.
        """
        self._sync_text(view)
        # Строки групп публикуются раньше `timeline`: лента ссылается на
        # `activity_groups[run_id]`, и клиент не должен увидеть группу без строк.
        step_groups = view.group_headers()
        if step_groups != self._step_groups:
            self._step_groups = step_groups
        group_rows = view.group_rows()
        if group_rows != self.activity_groups:
            self.activity_groups = group_rows
        self._sync_lists(view)
        receipts = [dict(item) for item in view.receipts]
        if receipts != self._receipts:
            self._receipts = receipts
        self._activity_rows = [dict(item) for item in view._activity_rows]
        self._activity_calls = {key: dict(value) for key, value in view._activity_calls.items()}
        self._cursor = view.cursor
        self._run_id = view.run_id
        if is_terminal_run_status(view.status):
            self.outbox = []
        self._assistant_index = view.assistant_index

    def _sync_lists(self, view: ChatView) -> None:
        """Списки: сообщения (backend-only), карточки, план, строки действий и лента."""
        changed: list[str] = []
        message_rows = [dict(item) for item in view.messages]
        if message_rows != self._messages:
            self._messages = message_rows
            changed.append('_messages')
        for name in ('approvals', 'todos', 'activity', 'timeline'):
            value = [dict(item) for item in getattr(view, name)]
            if value != getattr(self, name):
                setattr(self, name, value)
                changed.append(name)
        if changed:
            _log.debug('reflex: состояние экрана обновлено', extra={'fields': changed})
        has_activity = bool(view.activity)
        if has_activity != self.has_activity:
            self.has_activity = has_activity

    def _notify(self, text: str, kind: str = 'info') -> None:
        """Показать служебное сообщение с тоном.

        Тон отделён от текста: «разговор занят» и «не удалось отправить» — разные
        события, а заливка единственный визуальный признак этой разницы.
        """
        self.notice = text
        if text:
            self.notice_kind = kind

    def _sync_text(self, view: ChatView) -> None:
        """Скалярные поля проекции."""
        for name in (
            'status',
            'notice',
            'notice_kind',
            'activity_summary',
            'activity_summary_short',
            'activity_severity',
            'activity_announce',
            'activity_hidden_count',
            'answer_caveat',
        ):
            value = getattr(view, name)
            if value != getattr(self, name):
                setattr(self, name, value)

    def _reset_view(self) -> None:
        """Очистить проекцию перед новым/загруженным разговором."""
        self._messages = []
        self._receipts = []
        self.timeline = []
        self.outbox = []
        self.approvals = []
        self.todos = []
        self.activity = []
        self.activity_groups = {}
        self.activity_summary = ''
        self.activity_summary_short = ''
        self.activity_severity = 'idle'
        self.activity_announce = ''
        self.activity_hidden_count = 0
        self.has_activity = False
        self.answer_caveat = ''
        self._activity_rows = []
        self._activity_calls = {}
        self._step_groups = []
        self.status = 'idle'
        self._notify('', 'info')
        self._cursor = -1
        self._run_id = ''
        self._assistant_index = -1
        self._following_run_id = ''
        self._conversation_id = ''
        self._thread_id = ''
        self.selected_agent_id = ''
        self.reset_composer_context()
        self._principal_user_id = ''
        self._pending_turn_key = ''
        self.deciding = False
        self._stop_watcher()
        self.connection_status = CONNECTED
        self._detached_notice = False
