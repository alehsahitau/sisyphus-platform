"""ForkAdvisorService: durable-группа после завершённого обычного хода.

Сервис проверяет eligibility (завершённый интерактивный запуск, живой разговор
владельца, непустые запрос и ответ), спрашивает советника и создаёт группу:
предложение без запуска либо спекулятивную группу с двумя read-only ветками.
Любой сбой остаётся предупреждением и не влияет на исходный запуск; тексты
ответов и промптов в логи не попадают.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.conversations.fork import fork_source_excerpt
from src.application.events import RunStatus
from src.application.speculative_fork.dto import ForkGroupRecord
from src.domain.speculative_fork import (
    FORK_ADVISOR_MIN_ANSWER_CHARS,
    ForkAdvice,
    ForkAdviceDecision,
    ForkGroupKind,
    ForkGroupStatus,
    downgrade_fork_advice,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.history import ConversationHistoryService
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import RunRepositoryPort
    from src.application.speculative_fork.ports import ForkAdvisorPort, ForkGroupRepositoryPort
    from src.application.speculative_fork.start import StartSpeculativeForkUseCase

__all__ = ['ForkAdvisorService']

_log = logging.getLogger(__name__)


class ForkAdvisorService:
    """Оркестратор ForkAdvisor после успешной финализации обычного хода."""

    def __init__(  # noqa: PLR0913 - явный DI сервиса
        self,
        *,
        advisor: ForkAdvisorPort | None,
        groups: ForkGroupRepositoryPort,
        runs: RunRepositoryPort,
        history: ConversationHistoryService | None,
        conversations: ConversationRepositoryPort,
        start_speculative: StartSpeculativeForkUseCase | None = None,
        speculative_fork_enabled: bool = False,
        fork_advisor_enabled: bool = True,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сервис; `advisor=None` или выключенный флаг — no-op."""
        self._advisor = advisor
        self._groups = groups
        self._runs = runs
        self._history = history
        self._conversations = conversations
        self._start_speculative = start_speculative
        self._speculative_fork_enabled = speculative_fork_enabled
        self._fork_advisor_enabled = fork_advisor_enabled
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: str(uuid4()))

    async def consider_completed_run(
        self,
        record: RunRecord,
        *,
        final_text: str,
    ) -> ForkGroupRecord | None:
        """Рассмотреть завершённый обычный ход и вернуть созданную/существующую группу."""
        if self._advisor is None or not self._fork_advisor_enabled:
            return None
        try:
            return await self._consider(record, final_text=final_text)
        except Exception as exc:  # noqa: BLE001 - сбой хука не влияет на исходный запуск
            _log.warning(
                'fork advisor: обработка завершённого хода не удалась',
                extra={
                    'code': 'fork_advisor_service_failed',
                    'run_id': getattr(record, 'run_id', ''),
                    'user_id': getattr(record, 'user_id', ''),
                    'error_type': type(exc).__name__,
                },
            )
            return None

    async def _consider(self, record: RunRecord, *, final_text: str) -> ForkGroupRecord | None:  # noqa: C901, PLR0911 - явные исходы
        """Внутренний eligibility-проход и создание группы."""
        if record.status is not RunStatus.COMPLETED or record.execution_class != 'interactive':
            return None
        text = (final_text or '').strip()
        if len(text) < FORK_ADVISOR_MIN_ANSWER_CHARS:
            _log.debug(
                'fork advisor: ответ слишком короткий для ветвления',
                extra={'code': 'fork_advisor_skipped', 'run_id': record.run_id, 'reason': 'short_answer'},
            )
            return None
        conversation = await self._conversations.get(record.conversation_id)
        if conversation is None or conversation.user_id != record.user_id:
            return None
        existing = await self._groups.get_by_source_run_id(record.run_id)
        if existing is not None:
            return existing
        user_request = await self._resolve_user_request(record)
        if not user_request:
            _log.debug(
                'fork advisor: пользовательский запрос для ветвления не найден',
                extra={'code': 'fork_advisor_skipped', 'run_id': record.run_id, 'reason': 'request_missing'},
            )
            return None
        advisor = self._advisor
        if advisor is None:
            return None
        try:
            decision = await advisor.advise(
                run_id=record.run_id,
                user_request=user_request,
                final_answer=text,
            )
        except Exception as exc:  # noqa: BLE001 - советник не должен ломать финал
            _log.warning(
                'fork advisor: советник недоступен',
                extra={'code': 'fork_advisor_fallback', 'run_id': record.run_id, 'error_type': type(exc).__name__},
            )
            return None
        if not isinstance(decision, ForkAdviceDecision):
            _log.warning(
                'fork advisor: невалидный результат советника',
                extra={'code': 'fork_advisor_fallback', 'run_id': record.run_id, 'error_type': type(decision).__name__},
            )
            return None
        advice = downgrade_fork_advice(
            decision.advice,
            fork_advisor_enabled=self._fork_advisor_enabled,
            speculative_fork_enabled=self._speculative_fork_enabled,
        )
        if advice is ForkAdvice.NO_FORK:
            _log.debug(
                'fork advisor: ветвление не нужно',
                extra={
                    'code': 'fork_advisor_no_fork',
                    'run_id': record.run_id,
                    'reason': decision.reason,
                    'confidence': decision.confidence,
                    'backend': decision.backend,
                    'duration_ms': decision.duration_ms,
                    'fallback': decision.fallback,
                },
            )
            return None
        is_speculative = advice is ForkAdvice.SPECULATIVE_AUTO_FORK
        kind = ForkGroupKind.SPECULATIVE if is_speculative else ForkGroupKind.PROPOSAL
        status = ForkGroupStatus.RUNNING if is_speculative else ForkGroupStatus.PROPOSED
        suggestion = ForkAdvice.SPECULATIVE_AUTO_FORK if is_speculative else ForkAdvice.PROPOSE_FORK
        now = self._clock()
        group = ForkGroupRecord(
            group_id=self._id_factory(),
            user_id=record.user_id,
            source_conversation_id=record.conversation_id,
            source_run_id=record.run_id,
            kind=kind,
            status=status,
            suggestion=suggestion,
            confidence=decision.confidence,
            source_title=conversation.title,
            source_excerpt=fork_source_excerpt(text),
            created_at=now,
            updated_at=now,
        )
        try:
            stored, created = await self._groups.create_group(group)
        except Exception as exc:  # noqa: BLE001 - сбой записи не влияет на исходный ход
            _log.error(
                'fork advisor: группа ветвления не создана',
                extra={
                    'code': 'fork_group_create_failed',
                    'run_id': record.run_id,
                    'user_id': record.user_id,
                    'error_type': type(exc).__name__,
                },
            )
            return None
        if not created:
            return stored
        _log.info(
            'fork advisor: группа ветвления создана',
            extra={
                'code': 'fork_group_created',
                'group_id': stored.group_id,
                'run_id': record.run_id,
                'kind': stored.kind.value,
                'suggestion': stored.suggestion.value,
                'confidence': stored.confidence,
                'backend': decision.backend,
                'duration_ms': decision.duration_ms,
            },
        )
        if not is_speculative:
            return stored
        return await self._start_speculative_branches(
            record, group=stored, final_text=text, conversation_title=conversation.title
        )

    async def _start_speculative_branches(
        self,
        record: RunRecord,
        *,
        group: ForkGroupRecord,
        final_text: str,
        conversation_title: str,
    ) -> ForkGroupRecord:
        """Запустить две ветки и вернуть актуальную группу; ошибки помечают `failed`."""
        if self._start_speculative is None:
            await self._fail_group(group.group_id, error_code='branch_start_failed')
            return await self._current_group(record, group) or group
        try:
            started = await self._start_speculative.start(
                record,
                group_id=group.group_id,
                source_title=conversation_title,
                final_answer=final_text,
            )
        except Exception as exc:  # noqa: BLE001 - запуск веток не должен ломать исходный ход
            _log.error(
                'fork advisor: запуск спекулятивных веток не удался',
                extra={
                    'code': 'speculative_fork_start_failed',
                    'group_id': group.group_id,
                    'run_id': record.run_id,
                    'error_type': type(exc).__name__,
                },
            )
            await self._fail_group(group.group_id, error_code='branch_start_failed')
            return await self._current_group(record, group) or group
        if started is not None:
            return started
        _log.warning(
            'fork advisor: ветки не запущены, группа помечена failed',
            extra={
                'code': 'fork_group_start_unavailable',
                'group_id': group.group_id,
                'run_id': record.run_id,
                'error_code': 'branch_start_failed',
            },
        )
        await self._fail_group(group.group_id, error_code='branch_start_failed')
        return await self._current_group(record, group) or group

    async def _resolve_user_request(self, record: RunRecord) -> str:
        """Вернуть последний пользовательский ход запуска (история, затем вход)."""
        if self._history is not None:
            try:
                messages = await self._history.user_messages_for_run(record.run_id)
            except Exception as exc:  # noqa: BLE001 - чтение истории не блокирует fallback
                _log.warning(
                    'fork advisor: история запуска недоступна',
                    extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
                )
                messages = ()
            if messages:
                content = messages[-1].content.strip()
                if content:
                    return content
        try:
            return (await self._runs.get_input(record.run_id) or '').strip()
        except Exception as exc:  # noqa: BLE001 - вход мог быть удалён терминалом
            _log.warning(
                'fork advisor: вход запуска недоступен',
                extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
            )
            return ''

    async def _fail_group(self, group_id: str, *, error_code: str) -> None:
        """Пометить группу `failed` best-effort."""
        try:
            await self._groups.fail_group(
                group_id,
                error_code=error_code,
                adjudication=None,
                now=self._clock(),
            )
        except Exception as exc:  # noqa: BLE001 - маркировка ошибки best-effort
            _log.warning(
                'fork advisor: группа не помечена failed',
                extra={'group_id': group_id, 'error_code': error_code, 'error_type': type(exc).__name__},
            )

    async def _current_group(self, record: RunRecord, group: ForkGroupRecord) -> ForkGroupRecord | None:
        """Перечитать группу владельца после запуска веток."""
        try:
            return await self._groups.get_for_user(user_id=record.user_id, group_id=group.group_id)
        except Exception as exc:  # noqa: BLE001 - чтение результата best-effort
            _log.warning(
                'fork advisor: группа не перечитана',
                extra={'group_id': group.group_id, 'error_type': type(exc).__name__},
            )
            return None
