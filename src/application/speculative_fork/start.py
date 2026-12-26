"""Запуск двух read-only спекулятивных веток в одной транзакции на ветку.

Ветки переотвечают последний пользовательский запрос источника стратегиями
`direct` и `alternative`; контекст — сообщения разговора до этого запроса.
Разговор, fork-запись, запуск, вход и строка ветки создаются атомарно:
сбой не оставляет видимой сироты, а повтор идемпотентен по номеру ветки.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

from src.application.conversations.dto import ConversationForkRecord
from src.application.conversations.fork import (
    fork_source_excerpt,
    normalize_fork_context,
)
from src.application.conversations.history import ConversationHistoryService
from src.application.speculative_fork.dto import ForkBranchRecord, ForkGroupRecord
from src.domain.speculative_fork import (
    SPECULATIVE_FORK_AGENT_ID,
    BranchStrategy,
    ForkGroupKind,
    ForkGroupStatus,
    branch_strategy_prompt,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from src.application.conversations.dto import ConversationRecord, MessageRecord
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import RequiredCredentialsResolverPort, TurnAcceptUnitOfWorkPort
    from src.application.secrets.dto import RunSecretRef
    from src.application.secrets.ports import UserSecretRefsPort
    from src.application.speculative_fork.ports import ForkGroupRepositoryPort

__all__ = ['StartSpeculativeForkUseCase']

_BRANCH_COUNT = 2

_log = logging.getLogger(__name__)


class StartSpeculativeForkUseCase:
    """Создать и поставить в очередь две спекулятивные ветки одной группы."""

    def __init__(  # noqa: PLR0913 - явный DI сценария запуска
        self,
        *,
        runs: RunCoordinator,
        unit_of_work: TurnAcceptUnitOfWorkPort,
        history: ConversationHistoryService | None,
        conversations: ConversationRepositoryPort,
        groups: ForkGroupRepositoryPort,
        credentials: RequiredCredentialsResolverPort | None = None,
        secrets: UserSecretRefsPort | None = None,
        agent_id: str = SPECULATIVE_FORK_AGENT_ID,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Сохранить порты приёма, историю, хранилище групп и границы секретов."""
        self._runs = runs
        self._unit_of_work = unit_of_work
        self._history = history
        self._conversations = conversations
        self._groups = groups
        self._credentials = credentials
        self._secrets = secrets
        self._agent_id = agent_id.strip() or SPECULATIVE_FORK_AGENT_ID
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def start(
        self,
        source_record: RunRecord,
        *,
        group_id: str,
        user_prompt: str = '',
        prior_context: Sequence[tuple[str, str]] | None = None,
        source_title: str = '',
        source_excerpt: str = '',
        final_answer: str = '',
    ) -> ForkGroupRecord | None:
        """Создать недостающие ветки группы (0/1) и вернуть актуальную группу."""
        try:
            return await self._start(
                source_record,
                group_id=group_id,
                user_prompt=user_prompt,
                prior_context=prior_context,
                source_title=source_title,
                source_excerpt=source_excerpt,
                final_answer=final_answer,
            )
        except Exception as exc:  # noqa: BLE001 - запуск веток не должен ронять исходный ход
            _log.error(
                'speculative fork: запуск веток не выполнен',
                extra={
                    'code': 'speculative_fork_start_failed',
                    'group_id': group_id,
                    'run_id': source_record.run_id,
                    'user_id': source_record.user_id,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            await self._fail_best_effort(group_id, error_code='branch_start_failed')
            return await self._current_group(user_id=source_record.user_id, group_id=group_id)

    async def _start(
        self,
        source_record: RunRecord,
        *,
        group_id: str,
        user_prompt: str,
        prior_context: Sequence[tuple[str, str]] | None,
        source_title: str,
        source_excerpt: str,
        final_answer: str,
    ) -> ForkGroupRecord | None:
        """Внутренний протокол запуска без перехвата внешних сбоев."""
        conversation = await self._conversations.get(source_record.conversation_id)
        if conversation is None or conversation.user_id != source_record.user_id:
            _log.warning(
                'speculative fork: исходный разговор недоступен',
                extra={
                    'code': 'speculative_fork_source_missing',
                    'group_id': group_id,
                    'source_conversation_id': source_record.conversation_id,
                },
            )
            return None
        group = await self._groups.get_for_user(user_id=source_record.user_id, group_id=group_id)
        if group is None or group.kind is not ForkGroupKind.SPECULATIVE:
            _log.warning(
                'speculative fork: группа не найдена или не спекулятивная',
                extra={'code': 'speculative_fork_group_missing', 'group_id': group_id},
            )
            return None
        if group.status is not ForkGroupStatus.RUNNING:
            return group
        last_user, prompt = await self._resolve_prompt(source_record, fallback=user_prompt)
        if not prompt:
            await self._fail_group(group_id, error_code='user_prompt_missing')
            return await self._current_group(user_id=source_record.user_id, group_id=group_id)
        context = await self._resolve_context(
            source_record,
            last_user=last_user,
            prompt=prompt,
            explicit=prior_context,
        )
        answer = await self._resolve_final_answer(source_record, fallback=final_answer)
        title = source_title.strip() or conversation.title
        excerpt = source_excerpt.strip() or (fork_source_excerpt(answer) if answer else '')
        existing = {branch.branch_index for branch in await self._groups.list_branches(group_id)}
        required = await self._required_credentials(user_id=source_record.user_id, provider=source_record.provider)
        secret_refs = await self._secret_refs(user_id=source_record.user_id)
        failed = False
        for branch_index, strategy in enumerate((BranchStrategy.DIRECT, BranchStrategy.ALTERNATIVE)):
            if branch_index in existing:
                continue
            if not await self._start_branch(
                source_record,
                conversation=conversation,
                group_id=group_id,
                branch_index=branch_index,
                strategy=strategy,
                prompt=prompt,
                context=context,
                title=title,
                excerpt=excerpt,
                required_credentials=required,
                secret_refs=secret_refs,
            ):
                failed = True
                break
        branches = await self._groups.list_branches(group_id)
        if failed or len(branches) != _BRANCH_COUNT:
            await self._fail_group(group_id, error_code='branch_start_failed')
            _log.warning(
                'speculative fork: группа веток не запущена',
                extra={
                    'code': 'fork_group_failed',
                    'group_id': group_id,
                    'error_code': 'branch_start_failed',
                    'branches': len(branches),
                },
            )
        return await self._current_group(user_id=source_record.user_id, group_id=group_id)

    async def _start_branch(  # noqa: PLR0913 - явный контракт одной ветки
        self,
        source_record: RunRecord,
        *,
        conversation: ConversationRecord,
        group_id: str,
        branch_index: int,
        strategy: BranchStrategy,
        prompt: str,
        context: tuple[tuple[str, str], ...],
        title: str,
        excerpt: str,
        required_credentials: tuple[str, ...],
        secret_refs: tuple[RunSecretRef, ...],
    ) -> bool:
        """Атомарно создать разговор/ветку/запуск/вход/строку ветки."""
        del conversation
        token = f'sisyphus:fork-group:{group_id}:{branch_index}'
        branch_id = str(uuid5(NAMESPACE_URL, f'{token}:branch'))
        conversation_id = f'conv_{uuid5(NAMESPACE_URL, f"{token}:conversation").hex}'
        run_id = uuid5(NAMESPACE_URL, f'{token}:run').hex
        branch_prompt = branch_strategy_prompt(prompt, strategy)
        if not branch_prompt:
            return False
        idempotency_key = f'fork-group:{group_id}:{branch_index}'
        record = self._runs.prepare_accept(
            conversation_id=conversation_id,
            thread_id=conversation_id,
            user_id=source_record.user_id,
            agent_id=self._agent_id,
            idempotency_key=idempotency_key,
            run_id=run_id,
            provider=source_record.provider,
            model=source_record.model,
            reasoning=source_record.reasoning,
            goal_id='',
            execution_class='speculative_fork',
            required_credentials=required_credentials,
            requested_model=source_record.model or '',
            requested_reasoning=source_record.reasoning or '',
            gearshift_gear='',
        )
        try:
            async with self._unit_of_work.begin() as tx:
                tx_conversations = tx.conversations or self._conversations
                history = self._history or ConversationHistoryService(
                    conversations=tx_conversations,
                    clock=self._clock,
                )
                stored, created = await tx.runs.accept_with_input(
                    run=record,
                    prompt=branch_prompt,
                    secret_refs=secret_refs,
                    fingerprint=None,
                )
                now = self._clock()
                if created:
                    await history.record_user_message(
                        conversation_id=stored.conversation_id,
                        user_id=stored.user_id,
                        thread_id=stored.thread_id,
                        agent_id=stored.agent_id,
                        run_id=stored.run_id,
                        content=branch_prompt,
                        conversations=tx_conversations,
                    )
                    await tx_conversations.create_fork(
                        ConversationForkRecord(
                            conversation_id=stored.conversation_id,
                            source_conversation_id=source_record.conversation_id,
                            source_run_id=source_record.run_id,
                            source_title=title,
                            source_excerpt=excerpt,
                            context_messages=context,
                            idempotency_key=idempotency_key,
                            run_id=stored.run_id,
                            created_at=now,
                        ),
                        now=now,
                    )
                else:
                    existing_fork = await tx_conversations.get_fork(stored.conversation_id)
                    if existing_fork is None:
                        await history.record_user_message(
                            conversation_id=stored.conversation_id,
                            user_id=stored.user_id,
                            thread_id=stored.thread_id,
                            agent_id=stored.agent_id,
                            run_id=stored.run_id,
                            content=branch_prompt,
                            conversations=tx_conversations,
                        )
                        await tx_conversations.create_fork(
                            ConversationForkRecord(
                                conversation_id=stored.conversation_id,
                                source_conversation_id=source_record.conversation_id,
                                source_run_id=source_record.run_id,
                                source_title=title,
                                source_excerpt=excerpt,
                                context_messages=context,
                                idempotency_key=idempotency_key,
                                run_id=stored.run_id,
                                created_at=now,
                            ),
                            now=now,
                        )
                fork_tx = tx.fork_groups or self._groups
                await fork_tx.add_branch(
                    ForkBranchRecord(
                        branch_id=branch_id,
                        group_id=group_id,
                        branch_index=branch_index,
                        conversation_id=stored.conversation_id,
                        run_id=stored.run_id,
                        strategy=strategy,
                        created_at=now,
                    )
                )
        except Exception as exc:  # noqa: BLE001 - сбой ветки откатывает её транзакцию
            _log.error(
                'speculative fork: ветка не создана, транзакция откатилась',
                extra={
                    'code': 'speculative_branch_start_failed',
                    'group_id': group_id,
                    'branch_index': branch_index,
                    'run_id': record.run_id,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            return False
        _log.info(
            'speculative fork: ветка запущена',
            extra={
                'code': 'speculative_branch_started',
                'group_id': group_id,
                'branch_index': branch_index,
                'run_id': record.run_id,
                'conversation_id': conversation_id,
                'agent_id': self._agent_id,
            },
        )
        return True

    async def _resolve_prompt(
        self,
        source_record: RunRecord,
        *,
        fallback: str,
    ) -> tuple[MessageRecord | None, str]:
        """Найти последний пользовательский ход запуска и его текст."""
        last_user: MessageRecord | None = None
        if self._history is not None:
            try:
                messages = await self._history.user_messages_for_run(source_record.run_id)
            except Exception as exc:  # noqa: BLE001 - чтение истории не должно терять fallback
                _log.warning(
                    'speculative fork: история запуска недоступна',
                    extra={'run_id': source_record.run_id, 'error_type': type(exc).__name__},
                )
                messages = ()
            if messages:
                last_user = messages[-1]
                if last_user.content.strip():
                    return last_user, last_user.content.strip()
        try:
            input_prompt = await self._runs.input_for(source_record.run_id)
        except Exception as exc:  # noqa: BLE001 - вход мог быть уже удалён терминалом
            _log.warning(
                'speculative fork: вход запуска недоступен',
                extra={'run_id': source_record.run_id, 'error_type': type(exc).__name__},
            )
            input_prompt = None
        prompt = (input_prompt or '').strip() or fallback.strip()
        return last_user, prompt

    async def _resolve_context(
        self,
        source_record: RunRecord,
        *,
        last_user: MessageRecord | None,
        prompt: str,
        explicit: Sequence[tuple[str, str]] | None,
    ) -> tuple[tuple[str, str], ...]:
        """Собрать нормализованный контекст строго до последнего пользовательского хода."""
        if explicit is not None:
            return tuple(
                (str(role), str(content))
                for role, content in explicit
                if role in {'user', 'assistant'} and isinstance(content, str)
            )
        try:
            if last_user is not None and last_user.seq > 0:
                prior = await self._conversations.list_messages_up_to(
                    source_record.conversation_id,
                    max_seq=last_user.seq - 1,
                )
                return normalize_fork_context(prior)
            all_messages = await self._conversations.list_messages_up_to(
                source_record.conversation_id,
                max_seq=2_147_483_647,
            )
        except Exception as exc:  # noqa: BLE001 - контекст не должен отменять ветку
            _log.warning(
                'speculative fork: контекст ветки недоступен',
                extra={
                    'conversation_id': source_record.conversation_id,
                    'error_type': type(exc).__name__,
                },
            )
            return ()
        target = prompt.strip()
        if not target:
            return ()
        for index in range(len(all_messages) - 1, -1, -1):
            message = all_messages[index]
            if message.role == 'user' and message.content.strip() == target:
                return normalize_fork_context(all_messages[:index])
        # Без точной позиции последнего запроса безопаснее не переносить контекст:
        # иначе в ветку попал бы финальный ответ источника.
        return ()

    async def _resolve_final_answer(self, source_record: RunRecord, *, fallback: str) -> str:
        """Вернуть финальный ответ источника из аргумента либо истории."""
        text = fallback.strip()
        if text:
            return text
        if self._history is not None:
            try:
                message = await self._history.message_for_run(source_record.run_id, role='assistant')
            except Exception as exc:  # noqa: BLE001 - выдержка не должна отменять ветку
                _log.warning(
                    'speculative fork: финальный ответ источника недоступен',
                    extra={'run_id': source_record.run_id, 'error_type': type(exc).__name__},
                )
                return ''
            return message.content.strip() if message is not None else ''
        return ''

    async def _required_credentials(self, *, user_id: str, provider: str) -> tuple[str, ...]:
        """Вывести имена требуемых ключей; сбой не блокирует запуск ветки."""
        if self._credentials is None:
            return ()
        try:
            return await self._credentials.resolve(user_id=user_id, provider=provider)
        except Exception as exc:  # noqa: BLE001 - метаданные ключей не блокируют ветку
            _log.warning(
                'speculative fork: требуемые ключи не определены',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
            )
            return ()

    async def _secret_refs(self, *, user_id: str) -> tuple[RunSecretRef, ...]:
        """Снять непрозрачные ссылки Secret Vault; сбой не блокирует ветку."""
        if self._secrets is None:
            return ()
        from src.domain.secrets_vault import SecretScope  # noqa: PLC0415 - нужен только на запуске

        try:
            return await self._secrets.refs_for_user(
                user_id,
                scopes=(SecretScope.LLM_PROVIDER, SecretScope.USER_MCP),
            )
        except Exception as exc:  # noqa: BLE001 - снимок ссылок не блокирует ветку
            _log.warning(
                'speculative fork: ссылки секретов не сняты',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
            )
            return ()

    async def _fail_group(self, group_id: str, *, error_code: str) -> None:
        """Пометить группу `failed`, не роняя вызывающий сценарий."""
        try:
            await self._groups.fail_group(
                group_id,
                error_code=error_code,
                adjudication=None,
                now=self._clock(),
            )
        except Exception as exc:  # noqa: BLE001 - маркировка ошибки best-effort
            _log.warning(
                'speculative fork: группа не помечена failed',
                extra={'group_id': group_id, 'error_code': error_code, 'error_type': type(exc).__name__},
            )

    async def _fail_best_effort(self, group_id: str, *, error_code: str) -> None:
        """Попытаться закрыть группу после внешнего сбоя."""
        await self._fail_group(group_id, error_code=error_code)

    async def _current_group(self, *, user_id: str, group_id: str) -> ForkGroupRecord | None:
        """Прочитать актуальное состояние группы владельца."""
        try:
            return await self._groups.get_for_user(user_id=user_id, group_id=group_id)
        except Exception as exc:  # noqa: BLE001 - чтение результата best-effort
            _log.warning(
                'speculative fork: группа не прочитана после запуска',
                extra={'group_id': group_id, 'error_type': type(exc).__name__},
            )
            return None
