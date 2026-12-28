"""Первый ход новой ветки разговора: серверный id, срез контекста и durable-приём."""

from __future__ import annotations

import contextlib
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.conversations.dto import (
    CONVERSATION_KIND_CHAT,
    ConversationForkRecord,
)
from src.application.conversations.fork import (
    fork_command_fingerprint,
    fork_source_excerpt,
    normalize_fork_context,
    normalize_modes,
)
from src.application.conversations.history import ConversationHistoryService
from src.application.errors import (
    ApplicationError,
    BusyError,
    ForbiddenError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
    RunExecutionUnavailableError,
    TurnAcceptWriteError,
    VersionConflictError,
    translate_selection_error,
)
from src.application.events import RunStatus
from src.application.runs.gearshift import GearshiftApplication, apply_gearshift
from src.application.runs.policy import ACTIVE_RUN_STATUSES
from src.application.runs.turn import MAX_TURN_PROMPT_CHARS, AcceptTurnUseCase, validate_reasoning_for_selection
from src.application.shared.dto import SelectionRequest, SelectionResult, StartForkedTurnCommand

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.dto import ConversationRecord, MessageRecord
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.identity.selection import ResolveAgentSelectionUseCase
    from src.application.llm.service import UserLLMProviderService
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import (
        GearshiftResolverPort,
        RequiredCredentialsResolverPort,
        TurnAcceptRunsPort,
        TurnAcceptUnitOfWorkPort,
    )
    from src.application.secrets.dto import RunSecretRef
    from src.application.secrets.ports import UserSecretRefsPort
    from src.application.shared.observability import TraceContextFactory

_log = logging.getLogger(__name__)

__all__ = ['StartForkedTurnUseCase']


def _safe_trace_value(provider: Callable[[], str | None] | None, *, run_id: str, field: str) -> str | None:
    """Прочитать значение trace-провайдера; сбой остаётся предупреждением."""
    if provider is None:
        return None
    try:
        value = provider()
    except Exception as exc:  # noqa: BLE001 - трейсинг не должен отменять приём хода
        _log.warning(
            'trace-контекст приёма ветки недоступен',
            extra={'run_id': run_id, 'field': field, 'error_type': type(exc).__name__},
        )
        return None
    return value if isinstance(value, str) and value else None


def _with_accept_trace(
    record: RunRecord,
    *,
    trace_parent_provider: Callable[[], str | None] | None,
    trace_id_provider: Callable[[], str | None] | None,
) -> RunRecord:
    """Дописать traceparent и trace_id активного accept-спана к записи ветки."""
    trace_parent = AcceptTurnUseCase._valid_trace_parent(
        _safe_trace_value(trace_parent_provider, run_id=record.run_id, field='trace_parent')
    )
    trace_id = AcceptTurnUseCase._valid_trace_id(
        _safe_trace_value(trace_id_provider, run_id=record.run_id, field='trace_id')
    )
    if trace_id is None:
        trace_id = AcceptTurnUseCase._trace_id_from_traceparent(trace_parent)
    if trace_parent == record.trace_parent and trace_id == record.trace_id:
        return record
    return replace(record, trace_parent=trace_parent, trace_id=trace_id)


class StartForkedTurnUseCase:
    """Принять первый ход ветки: новый разговор, срез контекста и запуск.

    Ветка создаётся lazily на первом ходе. Идентификатор нового разговора и
    `thread_id` генерирует сервер; клиент передаёт только исходный разговор и
    запуск. Обычный режим берёт срез после финального ответа `source_run_id`,
    режим `rewrite_last` — контекст до последней реплики пользователя и её
    старый текст как выдержку.
    """

    def __init__(  # noqa: PLR0913 - зависимости сценария передаются явно
        self,
        *,
        selection: ResolveAgentSelectionUseCase,
        runs: RunCoordinator,
        execution_mode: str,
        unit_of_work: TurnAcceptUnitOfWorkPort,
        history: ConversationHistoryService | None = None,
        conversations: ConversationRepositoryPort | None = None,
        credentials: RequiredCredentialsResolverPort | None = None,
        model_capabilities: UserLLMProviderService | None = None,
        secrets: UserSecretRefsPort | None = None,
        trace_context: TraceContextFactory | None = None,
        trace_parent_provider: Callable[[], str | None] | None = None,
        trace_id_provider: Callable[[], str | None] | None = None,
        id_factory: Callable[[], str] | None = None,
        clock: Callable[[], datetime] | None = None,
        gearshift: GearshiftResolverPort | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            selection: Резолвер выбора агента с серверной ACL-проверкой.
            runs: Координатор durable-состояния (подготовка записи запуска).
            execution_mode: Фактический режим; ветка принимается только в `worker`.
            unit_of_work: Транзакция приёма: запуск, вход, сообщение и fork вместе.
            history: Запись истории; при `None` создаётся поверх транзакционного порта.
            conversations: Хранилище разговоров для проверки владельца источника.
            credentials: Вывод несекретных имён ключей для resume; при `None` пусто.
            model_capabilities: Каталог метаданных моделей для проверки явного
                уровня reasoning; при `None` проверка не выполняется.
            secrets: Secret Vault service для снимка непрозрачных `secret_refs`
                владельца; при `None` снимок пуст.
            trace_context: Фабрика accept-спана; `None` — без трейсинга.
            trace_parent_provider: Источник W3C traceparent активного спана.
            trace_id_provider: Источник trace id активного спана.
            id_factory: Генератор идентификатора новой ветки (`uuid4().hex`).
            clock: Источник времени (тесты подменяют детерминированными часами).
            gearshift: Резолвер начальной передачи CognitiveGearshift для auto
                модели/reasoning; при `None` остаётся baseline-выбор.
        """
        self._selection = selection
        self._runs = runs
        self._execution_mode = execution_mode
        self._unit_of_work = unit_of_work
        self._history = history
        self._conversations = conversations
        self._credentials = credentials
        self._model_capabilities = model_capabilities
        self._secrets = secrets
        self._trace_context = trace_context
        self._trace_parent_provider = trace_parent_provider
        self._trace_id_provider = trace_id_provider
        self._id_factory = id_factory or (lambda: uuid4().hex)
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._gearshift = gearshift

    async def _required_credentials(self, *, user_id: str, provider: str) -> tuple[str, ...]:
        """Вернуть имена требуемых ключей; сбой вывода не блокирует приём."""
        if self._credentials is None:
            return ()
        try:
            return await self._credentials.resolve(user_id=user_id, provider=provider)
        except Exception as exc:  # noqa: BLE001 - метаданные ключей не должны блокировать приём
            _log.warning(
                'не удалось определить требуемые ключи запуска ветки',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
            )
            return ()

    async def _secret_refs(self, *, user_id: str) -> tuple[RunSecretRef, ...]:
        """Снять непрозрачные ссылки Secret Vault владельца; сбой не блокирует приём."""
        if self._secrets is None:
            return ()
        from src.domain.secrets_vault import SecretScope  # noqa: PLC0415 - нужен только на приёме

        try:
            return await self._secrets.refs_for_user(
                user_id,
                scopes=(SecretScope.LLM_PROVIDER, SecretScope.USER_MCP),
            )
        except Exception as exc:  # noqa: BLE001 - снимок ссылок не должен блокировать приём
            _log.warning(
                'не удалось снять ссылки секретов запуска ветки',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
            )
            return ()

    @staticmethod
    def _validate(command: StartForkedTurnCommand) -> None:
        """Проверить обязательные поля и длину первого хода."""
        missing = [
            field_name
            for field_name, value in (
                ('user_id', command.user_id),
                ('source_conversation_id', command.source_conversation_id),
                ('source_run_id', command.source_run_id),
                ('prompt', command.prompt),
            )
            if not isinstance(value, str) or not value.strip()
        ]
        if missing:
            raise InvalidCommandError(
                'Ход ветки не может быть выполнен: отсутствуют обязательные поля.',
                details={'missing': missing},
            )
        if len(command.prompt) > MAX_TURN_PROMPT_CHARS:
            raise InvalidCommandError(
                f'Текст хода длиннее {MAX_TURN_PROMPT_CHARS} символов: сократите его.',
                details={'reason': 'text_too_long', 'limit': MAX_TURN_PROMPT_CHARS},
            )

    def _resolve_selection(self, command: StartForkedTurnCommand) -> SelectionResult:
        """Разрешить агента через серверный резолвер с переводом отказов."""
        try:
            return self._selection.execute(
                SelectionRequest(
                    command=command.command,
                    modes=normalize_modes(command.modes),
                    session_agent_id=command.session_agent_id,
                    chat_profile=command.chat_profile,
                    user_role=command.user_role,
                )
            )
        except Exception as exc:
            raise translate_selection_error(exc) from exc

    async def _apply_gearshift(
        self,
        selection: SelectionResult,
        command: StartForkedTurnCommand,
    ) -> tuple[SelectionResult, GearshiftApplication, str | None]:
        """Применить резолвер передач до транзакции; вернуть resolved-выбор и run_id."""
        auto_requested = (selection.requested_model or '').strip().lower() in {'auto', 'best'} or (
            selection.requested_reasoning or ''
        ).strip().lower() == 'auto'
        provisional_run_id = self._runs.new_run_id() if self._gearshift is not None and auto_requested else None
        applied = await apply_gearshift(
            resolver=self._gearshift,
            selection=selection,
            run_id=provisional_run_id or '',
            prompt=command.prompt,
        )
        return applied.selection, applied, provisional_run_id

    def _new_conversation_id(self) -> str:
        """Сгенерировать серверный идентификатор ветки и проверить его форму."""
        conversation_id = self._id_factory()
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise InvalidCommandError('Не удалось сгенерировать идентификатор ветки.')
        return conversation_id.strip()

    async def execute(self, command: StartForkedTurnCommand) -> RunRecord:
        """Создать ветку и первый запуск либо вернуть существующий при повторе.

        Raises:
            RunExecutionUnavailableError: Режим не поддерживает исполнение worker'ом.
            InvalidCommandError: Нарушена форма команды или id фабрики.
            NotFoundError: Исходный разговор/ответ не найден либо ветка удалена.
            ForbiddenError: Исходный разговор или агент недоступны роли.
            IdempotencyConflictError: Тот же ключ ветвления связан с другой командой.
            BusyError: Разговор занят активным запуском, целью или веткой.
            VersionConflictError: Последняя реплика пользователя уже изменилась.
            TurnAcceptWriteError: Транзакция приёма откатилась.
        """
        if self._execution_mode != 'worker':
            _log.error(
                'ход ветки отклонён: режим исполнения не поддерживает worker',
                extra={
                    'user_id': command.user_id,
                    'source_conversation_id': command.source_conversation_id,
                    'execution_mode': self._execution_mode,
                },
            )
            raise RunExecutionUnavailableError(
                'Ход не принят: требуются PostgreSQL и worker.',
                details={'execution_mode': self._execution_mode},
            )
        self._validate(command)
        selection = self._resolve_selection(command)
        selection, applied, provisional_run_id = await self._apply_gearshift(selection, command)
        if (selection.requested_reasoning or '').strip().lower() != 'auto':
            await validate_reasoning_for_selection(selection, self._model_capabilities)
        key = command.idempotency_key.strip() if isinstance(command.idempotency_key, str) else ''
        idempotency_key = key or None
        fingerprint = (
            fork_command_fingerprint(command, agent_id=selection.agent_id) if idempotency_key is not None else None
        )
        required = await self._required_credentials(user_id=command.user_id, provider=selection.provider)
        secret_refs = await self._secret_refs(user_id=command.user_id)
        record: RunRecord | None = None
        source_conversation_id = command.source_conversation_id
        try:
            async with self._unit_of_work.begin() as tx:
                conversations = tx.conversations or self._conversations
                if conversations is None:  # pragma: no cover - контекст обязан нести порт
                    raise InvalidCommandError('Хранилище разговоров недоступно.')
                if idempotency_key is not None:
                    replay = await self._replay_existing(
                        runs=tx.runs,
                        conversations=conversations,
                        command=command,
                        selection=selection,
                        fingerprint=fingerprint,
                        idempotency_key=idempotency_key,
                    )
                    if replay is not None:
                        _log.info(
                            'повторная команда ветки: возвращён существующий запуск',
                            extra={
                                'run_id': replay.run_id,
                                'conversation_id': replay.conversation_id,
                                'source_conversation_id': source_conversation_id,
                            },
                        )
                        return replay
                conversation_id = self._new_conversation_id()
                record = self._runs.prepare_accept(
                    conversation_id=conversation_id,
                    thread_id=conversation_id,
                    user_id=command.user_id,
                    agent_id=selection.agent_id,
                    idempotency_key=idempotency_key,
                    run_id=provisional_run_id,
                    provider=selection.provider,
                    model=selection.model,
                    reasoning=selection.reasoning_effort,
                    goal_id='',
                    execution_class=command.execution_class,
                    required_credentials=required,
                    requested_model=selection.requested_model,
                    requested_reasoning=selection.requested_reasoning,
                    gearshift_gear=applied.gear,
                )
                trace_scope = (
                    self._trace_context(
                        session_id=conversation_id,
                        user_id=command.user_id,
                        metadata={
                            'run_id': record.run_id,
                            'conversation_id': conversation_id,
                            'agent': selection.agent_id,
                            'phase': 'accept',
                        },
                        tags=['run', 'accept'],
                    )
                    if self._trace_context is not None
                    else contextlib.nullcontext()
                )
                with trace_scope:
                    correlated = _with_accept_trace(
                        record,
                        trace_parent_provider=self._trace_parent_provider,
                        trace_id_provider=self._trace_id_provider,
                    )
                    source, cutoff, context_messages = await self._read_source_snapshot(
                        conversations=conversations,
                        runs=tx.runs,
                        command=command,
                    )
                    stored, created = await tx.runs.accept_with_input(
                        run=correlated,
                        prompt=command.prompt,
                        secret_refs=secret_refs,
                        fingerprint=fingerprint,
                    )
                    if not created or stored.status is not RunStatus.ACCEPTED:
                        raise TurnAcceptWriteError(
                            'Ход ветки не принят: хранилище не создало запуск.',
                            details={'source_conversation_id': source_conversation_id},
                        )
                    history = self._history or ConversationHistoryService(
                        conversations=conversations,
                        clock=self._clock,
                    )
                    await history.record_user_message(
                        conversation_id=stored.conversation_id,
                        user_id=stored.user_id,
                        thread_id=stored.thread_id,
                        agent_id=stored.agent_id,
                        run_id=stored.run_id,
                        content=command.prompt,
                        conversations=conversations,
                        conversation_kind=CONVERSATION_KIND_CHAT,
                    )
                    now = self._clock()
                    await conversations.create_fork(
                        ConversationForkRecord(
                            conversation_id=stored.conversation_id,
                            source_conversation_id=source_conversation_id,
                            source_run_id=command.source_run_id,
                            source_title=source.title or '',
                            source_excerpt=fork_source_excerpt(cutoff.content),
                            context_messages=context_messages,
                            idempotency_key=idempotency_key,
                            run_id=stored.run_id,
                            created_at=now,
                        ),
                        now=now,
                    )
                _log.info(
                    'ход ветки принят durable worker-ом',
                    extra={
                        'run_id': stored.run_id,
                        'conversation_id': stored.conversation_id,
                        'source_conversation_id': source_conversation_id,
                        'source_run_id': command.source_run_id,
                        'agent': selection.agent_id,
                        'selection_source': selection.source.value,
                        'user_id': command.user_id,
                        'gearshift_gear': applied.gear,
                        'gearshift_fallback': applied.fallback,
                        'gearshift_reason': applied.reason,
                    },
                )
                return stored
        except IdempotencyConflictError:
            _log.warning(
                'конфликт идемпотентности при приёме хода ветки',
                extra={
                    'user_id': command.user_id,
                    'source_conversation_id': source_conversation_id,
                    'source_run_id': command.source_run_id,
                },
            )
            raise
        except ApplicationError:
            raise
        except Exception as exc:
            _log.error(
                'приём хода ветки не зафиксирован: транзакция откатилась',
                extra={
                    'run_id': record.run_id if record is not None else '',
                    'conversation_id': record.conversation_id if record is not None else '',
                    'source_conversation_id': source_conversation_id,
                    'source_run_id': command.source_run_id,
                    'user_id': command.user_id,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            raise TurnAcceptWriteError(
                'Ход ветки не принят: хранилище не зафиксировало транзакцию. Повторите запрос с тем же ключом.',
                details={'source_conversation_id': source_conversation_id},
            ) from exc

    async def _owned_source(
        self,
        *,
        conversations: ConversationRepositoryPort,
        command: StartForkedTurnCommand,
    ) -> ConversationRecord:
        """Вернуть исходный разговор, проверив его существование и владельца."""
        source_conversation_id = command.source_conversation_id
        source = await conversations.get(source_conversation_id)
        if source is None:
            raise NotFoundError(
                'Исходный разговор не найден.',
                details={'source_conversation_id': source_conversation_id},
            )
        if source.user_id != command.user_id:
            _log.warning(
                'доступ к чужому источнику ветки отклонён',
                extra={'user_id': command.user_id, 'conversation_id': source_conversation_id},
            )
            raise ForbiddenError('Исходный разговор принадлежит другому пользователю.')
        return source

    async def _read_source_snapshot(
        self,
        *,
        conversations: ConversationRepositoryPort,
        runs: TurnAcceptRunsPort,
        command: StartForkedTurnCommand,
    ) -> tuple[ConversationRecord, MessageRecord, tuple[tuple[str, str], ...]]:
        """Проверить владельца источника и собрать снимок до финального ответа."""
        source = await self._owned_source(conversations=conversations, command=command)
        if not command.rewrite_last:
            cutoff = await conversations.get_message_by_run(command.source_run_id, role='assistant')
            if cutoff is None or cutoff.conversation_id != source.conversation_id:
                raise NotFoundError(
                    'Финальный ответ исходного запуска не найден.',
                    details={
                        'source_conversation_id': command.source_conversation_id,
                        'source_run_id': command.source_run_id,
                    },
                )
            messages = await conversations.list_messages_up_to(command.source_conversation_id, max_seq=cutoff.seq)
            return source, cutoff, normalize_fork_context(messages)
        await runs.lock_conversation_for_accept(
            user_id=command.user_id,
            conversation_id=source.conversation_id,
        )
        # Конкурентный ход в источник мог закоммититься между проверкой
        # владельца и взятием lock: владелец и снимок перечитываются под lock.
        source = await self._owned_source(conversations=conversations, command=command)
        return await self._read_rewrite_snapshot(
            conversations=conversations,
            runs=runs,
            source=source,
            command=command,
        )

    async def _read_rewrite_snapshot(
        self,
        *,
        conversations: ConversationRepositoryPort,
        runs: TurnAcceptRunsPort,
        source: ConversationRecord,
        command: StartForkedTurnCommand,
    ) -> tuple[ConversationRecord, MessageRecord, tuple[tuple[str, str], ...]]:
        """Проверить цель rewriting и собрать контекст строго до последней реплики пользователя."""
        source_conversation_id = command.source_conversation_id
        recent = await conversations.list_messages(source_conversation_id, limit=2)
        last_user_index = next(
            (index for index in range(len(recent) - 1, -1, -1) if recent[index].role == 'user'),
            None,
        )
        if last_user_index is None:
            raise NotFoundError(
                'Последняя реплика пользователя не найдена.',
                details={'source_conversation_id': source_conversation_id},
            )
        last_user = recent[last_user_index]
        for following in recent[last_user_index + 1 :]:
            if following.role != 'assistant' or following.run_id != last_user.run_id:
                raise InvalidCommandError(
                    'Переписать можно только последнюю реплику пользователя.',
                    details={'reason': 'rewrite_not_last', 'source_conversation_id': source_conversation_id},
                )
        if last_user.run_id != command.source_run_id:
            raise VersionConflictError(
                'Последняя реплика пользователя уже изменилась: обновите разговор.',
                details={'reason': 'rewrite_stale_target', 'source_conversation_id': source_conversation_id},
            )
        user_messages = await conversations.list_user_messages_for_run(last_user.run_id)
        if len(user_messages) != 1:
            raise InvalidCommandError(
                'Нельзя переписать реплику запуска с несколькими сообщениями пользователя.',
                details={'reason': 'rewrite_ambiguous', 'source_conversation_id': source_conversation_id},
            )
        run = await runs.get_run(last_user.run_id)
        if run is None or run.conversation_id != source_conversation_id or run.user_id != command.user_id:
            raise NotFoundError(
                'Исходный запуск не найден.',
                details={'source_conversation_id': source_conversation_id, 'source_run_id': last_user.run_id},
            )
        if run.status in ACTIVE_RUN_STATUSES:
            raise BusyError(
                'Разговор ещё выполняется: дождитесь завершения ответа.',
                details={'reason': 'rewrite_busy', 'source_run_id': last_user.run_id},
            )
        if command.prompt.strip() == last_user.content.strip():
            raise InvalidCommandError(
                'Текст сообщения не изменился.',
                details={'reason': 'rewrite_unchanged', 'source_run_id': last_user.run_id},
            )
        messages = await conversations.list_messages_up_to(source_conversation_id, max_seq=last_user.seq - 1)
        return source, last_user, normalize_fork_context(messages)

    async def _replay_existing(
        self,
        *,
        runs: TurnAcceptRunsPort,
        conversations: ConversationRepositoryPort,
        command: StartForkedTurnCommand,
        selection: SelectionResult,
        fingerprint: str | None,
        idempotency_key: str,
    ) -> RunRecord | None:
        """Вернуть существующий запуск ветки и сверить fingerprint команды."""
        await conversations.lock_fork_idempotency(
            source_conversation_id=command.source_conversation_id,
            idempotency_key=idempotency_key,
        )
        existing_fork = await conversations.get_fork_by_idempotency(
            source_conversation_id=command.source_conversation_id,
            idempotency_key=idempotency_key,
        )
        if existing_fork is None:
            return None
        branch = await conversations.get(existing_fork.conversation_id)
        if branch is None:
            raise NotFoundError(
                'Разговор ветки не найден.',
                details={'conversation_id': existing_fork.conversation_id},
            )
        if branch.user_id != command.user_id:
            _log.warning(
                'доступ к чужой ветке при повторе отклонён',
                extra={'user_id': command.user_id, 'conversation_id': existing_fork.conversation_id},
            )
            raise ForbiddenError('Ветка принадлежит другому пользователю.')
        run_id = existing_fork.run_id
        if not run_id:
            raise NotFoundError(
                'Запуск ветки не найден.',
                details={'conversation_id': existing_fork.conversation_id},
            )
        replay_record = self._runs.prepare_accept(
            conversation_id=existing_fork.conversation_id,
            thread_id=existing_fork.conversation_id,
            user_id=command.user_id,
            agent_id=selection.agent_id,
            idempotency_key=idempotency_key,
            run_id=run_id,
            provider=selection.provider,
            model=selection.model,
            reasoning=selection.reasoning_effort,
            goal_id='',
            execution_class=command.execution_class,
            required_credentials=(),
            requested_model=selection.requested_model,
            requested_reasoning=selection.requested_reasoning,
        )
        existing, created = await runs.accept_with_input(
            run=replay_record,
            prompt=None,
            secret_refs=None,
            fingerprint=fingerprint,
        )
        if created:
            # Исходная строка запуска исчезла: откатываем случайную вставку-заглушку.
            raise NotFoundError('Запуск ветки не найден.', details={'run_id': run_id})
        return existing
