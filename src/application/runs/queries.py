"""Запросы durable run core: снимок запуска, активный запуск, история и resume-план.

`GetRunSnapshotQuery` отдаёт состояние запуска вместе с ограниченной пачкой событий
и курсором (`next_seq`) — это основа восстановления проекции после reconnect/refresh.
Ownership проверяется здесь, а не в UI; запросы не меняют состояние.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.approvals.dto import decision_resume_payload
from src.application.errors import ForbiddenError, InvalidCommandError, NotFoundError
from src.application.events import EventKind, RunStatus
from src.application.runs.dto import ConversationRunState, ResumePlan, RunSnapshot, TerminalRun
from src.application.shared.query_limits import MAX_EVENT_PAGE, MAX_WORKSPACE_PAGE

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.approvals.dto import Proposal
    from src.application.approvals.ports import ProposalRepositoryPort
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import RunEventStorePort, RunRepositoryPort


class GetRunSnapshotQuery:
    """Прочитать согласованный снимок запуска и его событий.

    Запуск и страница журнала приходят из одного чтения
    (`RunRepositoryPort.get_run_snapshot`): иначе между `get` и `list_after`
    появлялся разрыв, а каждый тик polling'а стоил два SQL round-trip.

    Attributes:
        runs: Хранилище запусков и журнала.
    """

    def __init__(self, *, runs: RunRepositoryPort) -> None:
        """Собрать запрос.

        Args:
            runs: Хранилище запусков.
        """
        self._runs = runs

    async def execute(
        self,
        *,
        run_id: str,
        actor_user_id: str,
        after_seq: int = -1,
        limit: int = 200,
    ) -> RunSnapshot:
        """Вернуть запуск и события после курсора с проверкой владельца.

        Args:
            run_id: Идентификатор запуска.
            actor_user_id: Проверенный principal (ACL).
            after_seq: Последний уже полученный клиентом `seq` (`-1` — с начала).
            limit: Размер страницы (1..`MAX_EVENT_PAGE`).

        Returns:
            `RunSnapshot` с курсором `next_seq` для продолжения чтения.

        Raises:
            InvalidCommandError: Если `run_id`/`actor_user_id` пусты или пагинация вне диапазона.
            NotFoundError: Если запуск не найден.
            ForbiddenError: Если запуск принадлежит другому пользователю.
        """
        if not isinstance(run_id, str) or not run_id.strip():
            raise InvalidCommandError('Не указан запуск.')
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения запуска.')
        if after_seq < -1:
            raise InvalidCommandError('Курсор событий не может быть меньше -1.', details={'after_seq': after_seq})
        if not 1 <= limit <= MAX_EVENT_PAGE:
            raise InvalidCommandError(
                f'Размер страницы должен быть в диапазоне 1..{MAX_EVENT_PAGE}.',
                details={'limit': limit},
            )

        normalized_run_id = run_id.strip()
        actor = actor_user_id.strip()
        snapshot = await self._runs.get_run_snapshot(run_id=normalized_run_id, after_seq=after_seq, limit=limit)
        if snapshot is None:
            raise NotFoundError('Запуск не найден.', details={'run_id': normalized_run_id})
        if snapshot.run.user_id != actor:
            raise ForbiddenError('Запуск другого пользователя недоступен.')
        return snapshot


class GetActiveRunQuery:
    """Найти активный запуск разговора и его журнал (для восстановления после reload)."""

    def __init__(self, *, runs: RunRepositoryPort, events: RunEventStorePort) -> None:
        """Собрать запрос.

        Args:
            runs: Хранилище запусков.
            events: Журнал событий.
        """
        self._runs = runs
        self._events = events

    async def execute(self, *, conversation_id: str, actor_user_id: str) -> RunSnapshot | None:
        """Вернуть активный запуск и первый срез журнала либо `None`.

        За вызов читается не больше `MAX_EVENT_PAGE` событий: полный журнал в
        UI-state не выгружается. Остаток дочитывается polling'ом
        (`GetRunSnapshotQuery` с `after_seq=next_seq`), поэтому снимок не
        обещает полноту сразу после reload.

        Raises:
            InvalidCommandError: Пустой actor/conversation.
            ForbiddenError: Разговор/запуск принадлежит другому пользователю.
        """
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения запуска.')
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise InvalidCommandError('Не указан разговор.')
        run = await self._runs.find_active_by_conversation(conversation_id.strip())
        if run is None:
            return None
        if run.user_id != actor_user_id.strip():
            raise ForbiddenError('Запуск другого пользователя недоступен.')
        events = await self._events.list_after(run_id=run.run_id, after_seq=-1, limit=MAX_EVENT_PAGE)
        next_seq = events[-1].seq if events else -1
        return RunSnapshot(run=run, events=tuple(events), next_seq=next_seq)


class GetConversationRunQuery:
    """Состояние запуска разговора для восстановления экрана чата.

    Активный запуск отдаётся вместе с журналом: по нему UI продолжает чтение с
    курсора. Если активного нет, возвращается последний терминальный запуск и
    его `run.terminal`, иначе после перезагрузки страницы экран выглядел бы
    простаивающим, а причина сбоя терялась бы.

    Attributes:
        active: Запрос активного запуска (replay и follow).
        runs: Хранилище запусков для поиска последнего терминального.
        events: Журнал событий для причины терминального статуса.
    """

    def __init__(self, *, runs: RunRepositoryPort, events: RunEventStorePort) -> None:
        """Собрать запрос.

        Args:
            runs: Хранилище запусков.
            events: Журнал событий.
        """
        self._runs = runs
        self._events = events
        self._active = GetActiveRunQuery(runs=runs, events=events)

    async def execute(self, *, conversation_id: str, actor_user_id: str) -> ConversationRunState:
        """Вернуть активный запуск разговора либо его последний терминальный.

        Args:
            conversation_id: Разговор, открытый в чате.
            actor_user_id: Проверенный principal (ACL).

        Returns:
            `ConversationRunState` с заполненным `active` либо `terminal`; оба
            поля пусты, если в разговоре ещё не было запусков.

        Raises:
            InvalidCommandError: Пустой `conversation_id`/`actor_user_id`.
            ForbiddenError: Разговор/запуск принадлежит другому пользователю.
        """
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения запуска.')
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise InvalidCommandError('Не указан разговор.')
        active = await self._active.execute(conversation_id=conversation_id, actor_user_id=actor_user_id)
        if active is not None:
            return ConversationRunState(active=active)
        latest = await self._runs.find_latest_by_conversation(conversation_id.strip())
        if latest is None:
            return ConversationRunState()
        if latest.user_id != actor_user_id.strip():
            raise ForbiddenError('Запуск другого пользователя недоступен.')
        if not latest.is_terminal:
            # Между двумя чтениями запуск ещё не терминален, но уже не активен:
            # выдумывать статус нельзя — follower подхватит его при следующем чтении.
            return ConversationRunState()
        event = await self._events.find_last(run_id=latest.run_id, kind=EventKind.RUN_TERMINAL)
        return ConversationRunState(terminal=TerminalRun(run=latest, event=event))


class GetRunQuery:
    """Запуск по id с проверкой владельца.

    Чужой и неизвестный запуск неразличимы: оба дают `NotFoundError`, чтобы
    HTTP-граница не раскрывала существование чужого запуска.
    """

    def __init__(self, *, runs: RunRepositoryPort) -> None:
        """Собрать запрос.

        Args:
            runs: Хранилище запусков.
        """
        self._runs = runs

    async def execute(self, *, run_id: str, actor_user_id: str) -> RunRecord:
        """Вернуть запуск владельца.

        Raises:
            InvalidCommandError: Пустой `run_id`/`actor_user_id`.
            NotFoundError: Запуск не найден или принадлежит другому пользователю.
        """
        if not isinstance(run_id, str) or not run_id.strip():
            raise InvalidCommandError('Не указан запуск.')
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения запуска.')

        run = await self._runs.get(run_id.strip())
        if run is None or run.user_id != actor_user_id.strip():
            raise NotFoundError('Запуск не найден.', details={'run_id': run_id})
        return run


class ListRunsQuery:
    """История запусков пользователя для workspace (без журнала событий)."""

    def __init__(self, *, runs: RunRepositoryPort) -> None:
        """Собрать запрос.

        Args:
            runs: Хранилище запусков.
        """
        self._runs = runs

    async def execute(self, *, user_id: str, limit: int = 50) -> tuple[RunRecord, ...]:
        """Вернуть последние запуски пользователя от новых к старым.

        Args:
            user_id: Проверенный principal.
            limit: Размер страницы (1..`MAX_WORKSPACE_PAGE`).

        Returns:
            Запуски без событий; события читаются отдельным `GetRunSnapshotQuery`.

        Raises:
            InvalidCommandError: Если `user_id` пуст или `limit` вне диапазона.
        """
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidCommandError('Не указан пользователь для истории запусков.')
        if not 1 <= limit <= MAX_WORKSPACE_PAGE:
            raise InvalidCommandError(
                f'Размер страницы должен быть в диапазоне 1..{MAX_WORKSPACE_PAGE}.',
                details={'limit': limit},
            )
        return await self._runs.list_for_user(user_id=user_id.strip(), limit=limit)


class GetRunResumePlanQuery:
    """План безопасного продолжения HITL-batch'а после сбоя resume."""

    def __init__(self, *, runs: RunRepositoryPort, proposals: ProposalRepositoryPort) -> None:
        """Собрать запрос.

        Args:
            runs: Хранилище запусков.
            proposals: Хранилище предложений/решений.
        """
        self._runs = runs
        self._proposals = proposals

    async def execute(
        self,
        *,
        run_id: str,
        actor_user_id: str,
    ) -> ResumePlan | None:
        """Вернуть решения завершённого batch'а либо `None`, если resume не нужен.

        Возвращает план только для `awaiting_decision`, где все предложения
        последнего непустого batch'а уже решены. Предложения с пустым
        `batch_id` автоматически не возобновляются: порядок решений небезопасен.

        Raises:
            InvalidCommandError: Пустой run/actor.
            NotFoundError: Запуск не найден.
            ForbiddenError: Запуск принадлежит другому пользователю.
        """
        if not isinstance(run_id, str) or not run_id.strip():
            raise InvalidCommandError('Не указан запуск для продолжения.')
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для продолжения запуска.')
        run = await self._runs.get(run_id.strip())
        if run is None:
            raise NotFoundError('Запуск не найден.', details={'run_id': run_id})
        if run.user_id != actor_user_id.strip():
            raise ForbiddenError('Продолжить запуск может только его владелец.')
        if run.status is not RunStatus.AWAITING_DECISION:
            return None

        proposals = await self._proposals.list_by_run(run_id=run.run_id)
        ordered = _select_resume_batch(proposals)
        if ordered is None:
            return None
        stored = await self._proposals.get_decisions([proposal.proposal_id for proposal in ordered])
        decisions: list[dict[str, str]] = []
        for proposal in ordered:
            decision = stored.get(proposal.proposal_id)
            if decision is None:
                return None
            decisions.append(decision_resume_payload(decision))
        return ResumePlan(run_id=run.run_id, conversation_id=run.conversation_id, decisions=tuple(decisions))

    async def execute_many(  # noqa: C901 - линейный батч-протокол планов продолжения
        self,
        *,
        run_ids: Sequence[str],
        actor_user_id: str,
    ) -> dict[str, ResumePlan]:
        """Вернуть планы продолжения для набора запусков одним батчем.

        Неизвестные, чужие и не ожидающие решения запуски пропускаются: пакетный
        запрос для истории не раскрывает чужие id и не теряет планы остальных.
        """
        if not isinstance(actor_user_id, str) or not actor_user_id.strip():
            raise InvalidCommandError('Не указан пользователь для продолжения запуска.')
        ids = list(dict.fromkeys(item.strip() for item in run_ids if isinstance(item, str) and item.strip()))
        if not ids:
            return {}
        actor = actor_user_id.strip()
        runs = await self._runs.get_many(ids)
        awaiting = {
            run_id: run
            for run_id in ids
            if (run := runs.get(run_id)) is not None
            and run.user_id == actor
            and run.status is RunStatus.AWAITING_DECISION
        }
        if not awaiting:
            return {}
        proposals_by_run = await self._proposals.list_by_runs(run_ids=list(awaiting))
        selected: list[tuple[RunRecord, tuple[Proposal, ...]]] = []
        proposal_ids: list[str] = []
        for run_id, run in awaiting.items():
            ordered = _select_resume_batch(proposals_by_run.get(run_id, ()))
            if ordered is None:
                continue
            selected.append((run, ordered))
            proposal_ids.extend(proposal.proposal_id for proposal in ordered)
        if not selected:
            return {}
        stored = await self._proposals.get_decisions(proposal_ids)
        plans: dict[str, ResumePlan] = {}
        for run, ordered in selected:
            decisions: list[dict[str, str]] = []
            for proposal in ordered:
                decision = stored.get(proposal.proposal_id)
                if decision is None:
                    decisions = []
                    break
                decisions.append(decision_resume_payload(decision))
            if decisions:
                plans[run.run_id] = ResumePlan(
                    run_id=run.run_id,
                    conversation_id=run.conversation_id,
                    decisions=tuple(decisions),
                )
        return plans


def _select_resume_batch(proposals: Sequence[Proposal]) -> tuple[Proposal, ...] | None:  # noqa: C901 - линейный выбор batch'а
    """Выбрать строго последний batch с полными решениями в порядке `action_index`.

    Возвращает `None`, если предложений нет, у последнего batch'а пустой id,
    есть более свежие предложения или дублируются `action_index`.
    """
    if not proposals:
        return None
    batches: dict[str, list[Proposal]] = {}
    for proposal in proposals:
        if proposal.batch_id:
            batches.setdefault(proposal.batch_id, []).append(proposal)
    if not batches:
        return None

    def _latest_moment(items: list[Proposal]) -> datetime | None:
        moments = [item.created_at for item in items if item.created_at is not None]
        return max(moments) if moments else None

    ranked = sorted(
        batches.items(),
        key=lambda item: (
            _latest_moment(item[1]) is not None,
            _latest_moment(item[1]) or datetime.min.replace(tzinfo=UTC),
            item[0],
        ),
        reverse=True,
    )
    latest_batch_id, batch = ranked[0]
    latest_moment = _latest_moment(batch)

    # Не угадываем текущий interrupt: предложение или batch с тем же
    # временем может оказаться новее выбранного; автоматический resume
    # безопасен только для строго последнего batch.
    for proposal in proposals:
        if proposal.batch_id == latest_batch_id:
            continue
        if latest_moment is None:
            return None
        if proposal.created_at is not None and proposal.created_at >= latest_moment:
            return None

    ordered = sorted(batch, key=lambda proposal: (proposal.action_index, proposal.proposal_id))
    if len({proposal.action_index for proposal in ordered}) != len(ordered):
        return None
    return tuple(ordered)


__all__ = [
    'MAX_EVENT_PAGE',
    'MAX_WORKSPACE_PAGE',
    'GetActiveRunQuery',
    'GetConversationRunQuery',
    'GetRunQuery',
    'GetRunResumePlanQuery',
    'GetRunSnapshotQuery',
    'ListRunsQuery',
]
