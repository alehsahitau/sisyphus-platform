"""Сценарий пользовательского хода: проверка входа, разрешение агента и durable-приём.

Границы:
    - всё, что приходит из UI (`modes`, `command`), считается недоверенным и проходит
      серверный резолвер + ACL;
    - граф в процессе UI не исполняется: приём сохраняет запуск и вход, а исполняет
      его отдельный worker (`RunWorker`), поэтому события и lease живут в журнале;
    - без durable-хранилища и worker'а ход отклоняется `RunExecutionUnavailableError`,
      а не превращается в латентное исполнение без lease, метрик и атомарного финала.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from src.application.conversations.dto import conversation_kind_for
from src.application.errors import (
    ApplicationError,
    ForbiddenError,
    IdempotencyConflictError,
    InvalidCommandError,
    RunExecutionUnavailableError,
    TurnAcceptWriteError,
    translate_selection_error,
)
from src.application.events import RunStatus
from src.application.llm.capabilities import capability_supports_level
from src.application.runs.gearshift import apply_gearshift
from src.application.runs.policy import normalize_required_credentials
from src.application.shared.dto import SelectionRequest, SelectionResult, SubmitTurnCommand

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import Any

    from src.application.conversations.history import ConversationHistoryService
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.identity.selection import ResolveAgentSelectionUseCase
    from src.application.llm.service import UserLLMProviderService
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import (
        GearshiftResolverPort,
        RequiredCredentialsResolverPort,
        TurnAcceptContext,
        TurnAcceptUnitOfWorkPort,
    )
    from src.application.secrets.dto import RunSecretRef
    from src.application.secrets.ports import UserSecretRefsPort
    from src.application.shared.observability import TraceContextFactory

# Прикладной слой не импортирует `src.infrastructure`, поэтому здесь стандартный
# `logging`; namespace `src.*` подключается к тому же обработчику и фильтру масок.
_log = logging.getLogger(__name__)

#: Верхняя граница текста хода: защищает память и БД от гигантского тела.
#: Это форма, а не семантика; HTTP-граница проверяет ту же границу до сценария.
MAX_TURN_PROMPT_CHARS = 32_000

#: Формат W3C traceparent: `00-<32hex trace_id>-<16hex span_id>-<2hex flags>`.
_TRACEPARENT_PARTS = 4
_TRACEPARENT_VERSION = '00'
_TRACE_ID_HEX_LENGTH = 32
_SPAN_ID_HEX_LENGTH = 16
_TRACE_FLAGS_HEX_LENGTH = 2


async def snapshot_secret_refs(
    secrets: UserSecretRefsPort | None,
    *,
    user_id: str,
    log_event: str,
) -> tuple[RunSecretRef, ...]:
    """Снять непрозрачные ссылки Secret Vault владельца; сбой не блокирует приём."""
    if secrets is None:
        return ()
    from src.domain.secrets_vault import SecretScope  # noqa: PLC0415 - нужен только на приёме

    try:
        return await secrets.refs_for_user(
            user_id,
            scopes=(SecretScope.LLM_PROVIDER, SecretScope.USER_MCP),
        )
    except Exception as exc:  # noqa: BLE001 - снимок ссылок не должен блокировать приём
        _log.warning(
            log_event,
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
        return ()


async def resolve_required_credentials(
    credentials: RequiredCredentialsResolverPort | None,
    *,
    user_id: str,
    provider: str,
    log_event: str,
) -> tuple[str, ...]:
    """Вернуть имена требуемых ключей; сбой вывода не блокирует приём."""
    if credentials is None:
        return ()
    try:
        return await credentials.resolve(user_id=user_id, provider=provider)
    except Exception as exc:  # noqa: BLE001 - метаданные ключей не должны блокировать приём
        _log.warning(
            log_event,
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
        return ()


class TurnAcceptTransaction:
    """Общий путь записи запуска, входа и сообщения в транзакции приёма.

    Используется обычным пользовательским ходом, стартом фоновой задачи и
    continuation-пробуждением: запуск, неизменяемый вход и пользовательское
    (либо служебное) сообщение появляются одной транзакцией.
    """

    def __init__(self, *, history: ConversationHistoryService | None = None) -> None:
        """Запомнить сервис истории; без него сообщение не пишется."""
        self._history = history

    async def accept(
        self,
        tx: TurnAcceptContext,
        *,
        run: RunRecord,
        prompt: str,
        secret_refs: Sequence[RunSecretRef] = (),
        fingerprint: str | None = None,
        conversation_kind: str = 'chat',
        metadata: Mapping[str, Any] | None = None,
    ) -> tuple[RunRecord, bool]:
        """Сохранить запуск и вход, затем записать сообщение хода, если его нет."""
        stored, created = await tx.runs.accept_with_input(
            run=run,
            prompt=prompt,
            secret_refs=secret_refs,
            fingerprint=fingerprint,
        )
        if stored.status is RunStatus.ACCEPTED and self._history is not None:
            existing = await self._history.message_for_run(
                stored.run_id,
                role='user',
                conversations=tx.conversations,
            )
            if existing is None:
                await self._history.record_user_message(
                    conversation_id=stored.conversation_id,
                    user_id=stored.user_id,
                    thread_id=stored.thread_id,
                    agent_id=stored.agent_id,
                    run_id=stored.run_id,
                    content=prompt,
                    conversations=tx.conversations,
                    conversation_kind=conversation_kind,
                    metadata=metadata,
                )
        return stored, created


async def _require_conversation_owner(
    conversations: ConversationRepositoryPort | None,
    *,
    user_id: str,
    conversation_id: str,
) -> None:
    """Не пускать чужой conversation_id к checkpoint'у графа.

    `thread_id == conversation_id`, поэтому без этой проверки подставленный id
    открыл бы чужой контекст. Новый разговор (записи ещё нет) разрешён.
    """
    if conversations is None:
        return
    existing = await conversations.get(conversation_id)
    if existing is not None and existing.user_id != user_id:
        _log.warning(
            'доступ к чужому разговору отклонён',
            extra={'user_id': user_id, 'conversation_id': conversation_id},
        )
        raise ForbiddenError('Разговор принадлежит другому пользователю.')


def _sanitize_modes(modes: dict[str, str] | None) -> dict[str, str]:
    """Привести недоверенные `modes` к `dict[str, str]`, отбросив нестроковые значения.

    Резолвер ожидает строки; объект/`None` в payload иначе даёт `AttributeError`
    и внутренний сбой вместо предсказуемого выбора по умолчанию.
    """
    if not isinstance(modes, dict):
        return {}
    return {str(key): str(value) for key, value in modes.items() if isinstance(value, str) and value.strip()}


def command_fingerprint(command: SubmitTurnCommand, *, agent_id: str) -> str:
    """Вернуть устойчивый SHA-256 содержимого команды для идемпотентного приёма.

    Хэшируется структурная часть после серверного резолвера: разговор, контекст,
    разрешённый агент, текст хода, команда, режимы, профиль и подсказка сессии.
    Ссылки секретов намеренно исключены: это непрозрачные Credential-ссылки
    Vault, а не идентичность команды, и они не должны попадать даже в хэш.
    `user_id` и `user_role` тоже не входят: это владелец и ACL, а не
    содержимое хода.

    Вызывающий код считает хэш только при непустом `idempotency_key`: без ключа
    связывать содержимое не с чем, а лишняя производная от текста не нужна.
    """
    canonical = json.dumps(
        {
            'conversation_id': command.conversation_id,
            'thread_id': command.thread_id,
            'agent_id': agent_id,
            'prompt': command.prompt.strip(),
            'command': command.command or '',
            'modes': _sanitize_modes(command.modes),
            'chat_profile': command.chat_profile or '',
            'session_agent_id': command.session_agent_id or '',
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _fingerprint_for_idempotent(command: SubmitTurnCommand, *, agent_id: str) -> str | None:
    """Считать fingerprint только для команд, у которых есть ключ идемпотентности."""
    if not command.idempotency_key:
        return None
    return command_fingerprint(command, agent_id=agent_id)


class TurnPreparer:
    """Серверная проверка хода и разрешение агента (общая для всех входов)."""

    def __init__(self, *, selection: ResolveAgentSelectionUseCase) -> None:
        """Собрать подготовитель.

        Args:
            selection: Резолвер выбора агента с серверной ACL-проверкой.
        """
        self._selection = selection

    def prepare(self, command: SubmitTurnCommand) -> SelectionResult:
        """Проверить команду и разрешить агента.

        Raises:
            InvalidCommandError: Если отсутствуют обязательные поля команды.
            ForbiddenError: Если роль не имеет доступа к выбранному агенту.
            NotFoundError: Если агент не зарегистрирован.
        """
        self._validate(command)
        return self._resolve_selection(command)

    def _validate(self, command: SubmitTurnCommand) -> None:
        """Проверить обязательные поля команды (граница доверия).

        Значения приходят из JSON/формы, поэтому `None` и не-строки недопустимы:
        `str(None) == 'None'` прошло бы проверку на пустоту.
        """
        missing = [
            field_name
            for field_name, value in (
                ('user_id', command.user_id),
                ('conversation_id', command.conversation_id),
                ('thread_id', command.thread_id),
                ('prompt', command.prompt),
            )
            if not isinstance(value, str) or not value.strip()
        ]
        if missing:
            raise InvalidCommandError(
                'Ход не может быть выполнен: отсутствуют обязательные поля.',
                details={'missing': missing},
            )
        if command.thread_id != command.conversation_id:
            # thread_id выбирает checkpoint LangGraph: не привязывать его к
            # разговору значило бы позволить клиенту читать чужой контекст.
            raise InvalidCommandError(
                'thread_id должен совпадать с conversation_id.',
                details={'conversation_id': command.conversation_id},
            )
        if len(command.prompt) > MAX_TURN_PROMPT_CHARS:
            raise InvalidCommandError(
                f'Текст хода длиннее {MAX_TURN_PROMPT_CHARS} символов: сократите его.',
                details={'reason': 'text_too_long', 'limit': MAX_TURN_PROMPT_CHARS},
            )

    def _resolve_selection(self, command: SubmitTurnCommand) -> SelectionResult:
        """Разрешить агента через серверный резолвер, переводя ошибки в типизированные."""
        try:
            return self._selection.execute(
                SelectionRequest(
                    command=command.command,
                    modes=_sanitize_modes(command.modes),
                    session_agent_id=command.session_agent_id,
                    chat_profile=command.chat_profile,
                    user_role=command.user_role,
                )
            )
        except Exception as exc:
            raise translate_selection_error(exc) from exc


async def validate_reasoning_for_selection(
    selection: SelectionResult,
    resolver: UserLLMProviderService | None,
) -> None:
    """Проверить явный reasoning по метаданным выбранной модели.

    Неизвестная capability не блокирует существующий контракт (провайдер мог
    не отдать `/models`); подтверждённый отказ или несовпадение уровня
    отклоняются до записи запуска, чтобы UI не показывал неисполнимый выбор.

    Raises:
        InvalidCommandError: Если уровень точно не поддерживается моделью.
    """
    level = (selection.reasoning_effort or 'auto').strip().lower()
    if level == 'auto' or resolver is None:
        return
    try:
        capability = await resolver.resolve_capability(provider=selection.provider, model=selection.model)
    except Exception as exc:  # noqa: BLE001 - метаданные не должны блокировать приём неизвестной модели
        _log.warning(
            'приём хода: capability модели не разрешена',
            extra={
                'provider': selection.provider,
                'model': selection.model,
                'error_type': type(exc).__name__,
            },
        )
        return
    if capability.reasoning_supported is None and not capability.reasoning_levels:
        return
    supported = capability_supports_level(capability, level)
    if supported is not False:
        return
    allowed = tuple(capability.reasoning_levels) or (('none',) if capability.reasoning_toggle else ())
    _log.warning(
        'приём хода: reasoning не поддерживается выбранной моделью',
        extra={
            'provider': selection.provider,
            'model': selection.model,
            'reasoning': level,
            'supported': bool(capability.reasoning_supported),
        },
    )
    raise InvalidCommandError(
        f'Уровень reasoning {level!r} не поддерживается выбранной моделью.',
        details={'reason': 'unsupported_reasoning', 'allowed': list(allowed)},
    )


class AcceptTurnUseCase:
    """Принять ход durable-запуском, не исполняя его в процессе UI.

    Единственный путь доставки событий — журнал: worker захватывает запуск по
    lease, исполняет его и пишет события; UI читает их по курсору. Поэтому приём
    разрешён только в режиме `worker`: в `inprocess` исполнять запуск некому, и
    принятый ход остался бы навсегда `accepted`.
    """

    def __init__(  # noqa: PLR0913 - сценарий приёма получает порты и trace-провайдеры явно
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
        gearshift: GearshiftResolverPort | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            selection: Резолвер выбора агента с серверной ACL-проверкой.
            runs: Координатор durable-состояния (обязателен: режим без исполнения).
            execution_mode: Фактический режим инсталляции; приём разрешён только
                в `worker`, иначе ход отклоняется до записи.
            unit_of_work: Транзакция приёма; без неё разговор, ход и запуск
                фиксировались бы раздельно.
            history: Запись истории разговора (при `None` история не ведётся).
            conversations: Репозиторий разговоров для проверки владельца.
            credentials: Вывод несекретных имён ключей для resume; при `None` пусто.
            model_capabilities: Каталог метаданных моделей для проверки явного
                уровня reasoning; при `None` проверка не выполняется.
            secrets: Secret Vault service для снимка непрозрачных `secret_refs`
                владельца; при `None` снимок пуст.
            trace_context: Фабрика спана/лог-контекста приёма; `None` — без трейсинга.
            trace_parent_provider: Источник W3C traceparent активного accept-спана
                (composition root); снимок сохраняется в `app.runs.trace_parent`.
            trace_id_provider: Источник trace_id активного accept-спана; снимок
                сохраняется в `app.runs.trace_id` без перезаписи при resume.
            gearshift: Резолвер начальной передачи CognitiveGearshift для auto
                модели/reasoning; при `None` остаётся baseline-выбор.
        """
        self._preparer = TurnPreparer(selection=selection)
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
        self._gearshift = gearshift
        self._turn_tx = TurnAcceptTransaction(history=history)

    async def _validate_reasoning(self, selection: SelectionResult) -> None:
        """Проверить явный reasoning по метаданным выбранной модели."""
        await validate_reasoning_for_selection(selection, self._model_capabilities)

    async def _required_credentials(self, *, user_id: str, provider: str) -> tuple[str, ...]:
        """Вернуть имена требуемых ключей; сбой вывода не блокирует приём."""
        return await resolve_required_credentials(
            self._credentials,
            user_id=user_id,
            provider=provider,
            log_event='не удалось определить требуемые ключи запуска',
        )

    async def _secret_refs(self, *, user_id: str) -> tuple[RunSecretRef, ...]:
        """Снять непрозрачные ссылки Secret Vault владельца; сбой не блокирует приём."""
        return await snapshot_secret_refs(
            self._secrets,
            user_id=user_id,
            log_event='не удалось снять ссылки секретов запуска',
        )

    @staticmethod
    def _valid_trace_id(value: object) -> str | None:
        """Вернуть 32-hex lower trace id либо `None` (CHECK `app.runs.trace_id`)."""
        if not isinstance(value, str) or len(value) != _TRACE_ID_HEX_LENGTH:
            return None
        if any(char not in '0123456789abcdef' for char in value) or value == '0' * _TRACE_ID_HEX_LENGTH:
            return None
        return value

    @staticmethod
    def _trace_id_from_traceparent(trace_parent: str | None) -> str | None:
        """Извлечь trace id из валидного W3C traceparent и отклонить нулевые id."""
        if not isinstance(trace_parent, str):
            return None
        parts = trace_parent.split('-')
        if (
            len(parts) != _TRACEPARENT_PARTS
            or parts[0] != _TRACEPARENT_VERSION
            or len(parts[1]) != _TRACE_ID_HEX_LENGTH
            or len(parts[2]) != _SPAN_ID_HEX_LENGTH
            or len(parts[3]) != _TRACE_FLAGS_HEX_LENGTH
        ):
            return None
        if any(any(char not in '0123456789abcdef' for char in part) for part in parts[1:]):
            return None
        if parts[2] == '0' * _SPAN_ID_HEX_LENGTH:
            return None
        return AcceptTurnUseCase._valid_trace_id(parts[1])

    @classmethod
    def _valid_trace_parent(cls, value: object) -> str | None:
        """Проверить W3C traceparent перед записью в CHECK `app.runs.trace_parent`."""
        if not isinstance(value, str):
            return None
        return value if cls._trace_id_from_traceparent(value) is not None else None

    def _safe_trace_value(self, provider: Callable[[], str | None] | None, *, run_id: str, field: str) -> str | None:
        """Прочитать значение провайдера трейсинга; сбой остаётся предупреждением."""
        if provider is None:
            return None
        try:
            value = provider()
        except Exception as exc:  # noqa: BLE001 - трейсинг не должен отменять приём хода
            _log.warning(
                'trace-контекст приёма недоступен',
                extra={'run_id': run_id, 'field': field, 'error_type': type(exc).__name__},
            )
            return None
        return value if isinstance(value, str) and value else None

    def _with_accept_trace(self, record: RunRecord) -> RunRecord:
        """Дописать traceparent и trace_id активного accept-спана к записи запуска."""
        trace_parent = self._valid_trace_parent(
            self._safe_trace_value(
                self._trace_parent_provider,
                run_id=record.run_id,
                field='trace_parent',
            )
        )
        trace_id = self._valid_trace_id(
            self._safe_trace_value(
                self._trace_id_provider,
                run_id=record.run_id,
                field='trace_id',
            )
        )
        if trace_id is None:
            trace_id = self._trace_id_from_traceparent(trace_parent)
        if trace_parent == record.trace_parent and trace_id == record.trace_id:
            return record
        return replace(record, trace_parent=trace_parent, trace_id=trace_id)

    async def execute(self, command: SubmitTurnCommand) -> RunRecord:
        """Сохранить запуск и входной ход, вернув запись для подписки UI.

        Приём, ход в истории и разговор фиксируются одной транзакцией. Сбой
        записи истории откатывает запуск и вход, а клиент повторяет тот же
        `idempotency_key`.

        Args:
            command: Валидированная на границе UI команда хода.

        Returns:
            Сохранённый `RunRecord` в статусе `accepted` (или существующий при повторе).

        Raises:
            RunExecutionUnavailableError: Режим не поддерживает исполнение хода.
            InvalidCommandError: Если отсутствуют обязательные поля команды.
            ForbiddenError: Если роль не имеет доступа к выбранному агенту.
            NotFoundError: Если агент не зарегистрирован.
            IdempotencyConflictError: Тот же ключ уже связан с другой командой.
            TurnAcceptWriteError: Хранилище не зафиксировало транзакцию приёма.
        """
        if self._execution_mode != 'worker':
            _log.error(
                'ход отклонён: режим исполнения не поддерживает worker',
                extra={
                    'user_id': command.user_id,
                    'conversation_id': command.conversation_id,
                    'execution_mode': self._execution_mode,
                },
            )
            raise RunExecutionUnavailableError(
                'Ход не принят: требуются PostgreSQL и worker.',
                details={'execution_mode': self._execution_mode},
            )
        selection = self._preparer.prepare(command)
        record = self._runs.prepare_accept(
            conversation_id=command.conversation_id,
            thread_id=command.thread_id,
            user_id=command.user_id,
            agent_id=selection.agent_id,
            idempotency_key=command.idempotency_key or None,
            provider=selection.provider,
            model=selection.model,
            reasoning=selection.reasoning_effort,
            goal_id=command.goal_id,
            execution_class=command.execution_class,
            required_credentials=(),
            requested_model=selection.requested_model,
            requested_reasoning=selection.requested_reasoning,
            gearshift_gear='',
        )
        applied = await apply_gearshift(
            resolver=self._gearshift,
            selection=selection,
            run_id=record.run_id,
            prompt=command.prompt,
        )
        selection = applied.selection
        record = replace(
            record,
            provider=selection.provider,
            model=selection.model,
            reasoning=selection.reasoning_effort,
            gearshift_gear=applied.gear,
        )
        if (selection.requested_reasoning or '').strip().lower() != 'auto':
            await self._validate_reasoning(selection)
        fingerprint = _fingerprint_for_idempotent(command, agent_id=selection.agent_id)
        required = await self._required_credentials(user_id=command.user_id, provider=selection.provider)
        record = replace(record, required_credentials=normalize_required_credentials(required))
        secret_refs = await self._secret_refs(user_id=command.user_id)
        conversation_kind = conversation_kind_for(command.execution_class)
        trace_scope = (
            self._trace_context(
                session_id=command.conversation_id,
                user_id=command.user_id,
                metadata={
                    'run_id': record.run_id,
                    'conversation_id': command.conversation_id,
                    'agent': selection.agent_id,
                    'phase': 'accept',
                },
                tags=['run', 'accept'],
            )
            if self._trace_context is not None
            else contextlib.nullcontext()
        )
        with trace_scope:
            correlated = self._with_accept_trace(record)
            stored, created = await self._accept_transaction(
                command=command,
                record=correlated,
                fingerprint=fingerprint,
                conversation_kind=conversation_kind,
                secret_refs=secret_refs,
            )
            if created:
                _log.info(
                    'ход принят durable worker-ом',
                    extra={
                        'run_id': stored.run_id,
                        'conversation_id': command.conversation_id,
                        'agent': selection.agent_id,
                        'selection_source': selection.source.value,
                        'user_id': command.user_id,
                        'gearshift_gear': applied.gear,
                        'gearshift_fallback': applied.fallback,
                        'gearshift_reason': applied.reason,
                    },
                )
            else:
                _log.info(
                    'повторная команда: возвращён существующий запуск',
                    extra={
                        'run_id': stored.run_id,
                        'conversation_id': command.conversation_id,
                        'gearshift_gear': applied.gear,
                        'gearshift_fallback': applied.fallback,
                        'gearshift_reason': applied.reason,
                    },
                )
        return stored

    async def _accept_transaction(
        self,
        *,
        command: SubmitTurnCommand,
        record: RunRecord,
        fingerprint: str | None,
        conversation_kind: str,
        secret_refs: tuple[RunSecretRef, ...],
    ) -> tuple[RunRecord, bool]:
        """Зафиксировать запуск, вход и сообщение одной транзакцией приёма."""
        stored: RunRecord | None = None
        created = False
        try:
            await _require_conversation_owner(
                self._conversations,
                user_id=command.user_id,
                conversation_id=command.conversation_id,
            )
            async with self._unit_of_work.begin() as tx:
                stored, created = await self._turn_tx.accept(
                    tx,
                    run=record,
                    prompt=command.prompt,
                    secret_refs=secret_refs,
                    fingerprint=fingerprint,
                    conversation_kind=conversation_kind,
                )
        except IdempotencyConflictError as exc:
            _log.warning(
                'конфликт идемпотентности при приёме хода',
                extra={
                    'user_id': command.user_id,
                    'conversation_id': command.conversation_id,
                    'error_type': type(exc).__name__,
                },
            )
            raise
        except ApplicationError:
            raise
        except Exception as exc:
            _log.error(
                'приём хода не зафиксирован: транзакция откатилась',
                extra={
                    'run_id': record.run_id,
                    'conversation_id': command.conversation_id,
                    'user_id': command.user_id,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            raise TurnAcceptWriteError(
                'Ход не принят: хранилище не зафиксировало транзакцию. Повторите запрос с тем же ключом.',
                details={'conversation_id': command.conversation_id},
            ) from exc
        if stored is None:  # pragma: no cover - транзакция без результата не возвращается
            raise TurnAcceptWriteError(
                'Ход не принят: хранилище не зафиксировало транзакцию. Повторите запрос с тем же ключом.',
                details={'conversation_id': command.conversation_id},
            )
        return stored, created


__all__ = [
    'MAX_TURN_PROMPT_CHARS',
    'AcceptTurnUseCase',
    'TurnAcceptTransaction',
    'TurnPreparer',
    'command_fingerprint',
    'resolve_required_credentials',
    'snapshot_secret_refs',
]
