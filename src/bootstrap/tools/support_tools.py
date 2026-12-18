"""Read-only инструменты агента поддержки: справка и диагностика запуска.

Инструменты не меняют пользовательские данные, не ходят во внешние сервисы и
не принимают `user_id` от модели: владелец берётся из `RunnableConfig`.
Диагностика возвращается компактной сводкой и маскируется на границе
инструмента.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from langchain_core.runnables import RunnableConfig  # noqa: TC002 - нужен в runtime для схемы инструмента
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from src.application.approvals.dto import ProposalStatus
from src.application.approvals.proposal_service import (
    PROPOSE_SUPPORT_ISSUE_TOOL,
    SUPPORT_ISSUE_SECTION,
    support_issue_hash,
    support_issue_request,
)
from src.application.shared.operations import payload_hash
from src.application.support.docs import MAX_QUERY_CHARS, SEARCH_LIMIT_MAX, UserDocsService
from src.application.support.ports import IssuePublishError
from src.bootstrap.tools.tool_envelope import fail_envelope as _fail, ok_envelope as _ok
from src.infrastructure.masking import mask_data
from src.infrastructure.support.user_docs import FileDocsCatalog

if TYPE_CHECKING:
    from src.application.approvals.dto import Proposal
    from src.application.approvals.ports import ProposalRepositoryPort, WriteOperationJournalPort
    from src.application.support.diagnostics import SupportDiagnosticsService
    from src.application.support.ports import IssuePublisherPort

__all__ = ['build_support_tools']

_log = logging.getLogger(__name__)


def _user_id(config: RunnableConfig) -> str:
    """Достать `user_id` из `RunnableConfig.configurable`."""
    configurable = config.get('configurable') if isinstance(config, dict) else None
    value = configurable.get('user_id') if isinstance(configurable, dict) else None
    return str(value or '').strip()


def _run_id(config: RunnableConfig) -> str:
    """Достать `run_id` текущего запуска из `RunnableConfig.configurable`."""
    configurable = config.get('configurable') if isinstance(config, dict) else None
    value = configurable.get('run_id') if isinstance(configurable, dict) else None
    return str(value or '').strip()


class DocsSearchArgs(BaseModel):
    """Аргументы поиска по пользовательской справке."""

    query: str = Field(min_length=1, max_length=MAX_QUERY_CHARS, description='Симптом или вопрос пользователя.')
    limit: int = Field(default=5, ge=1, le=SEARCH_LIMIT_MAX, description='Сколько страниц вернуть.')


class RunDiagnosticsArgs(BaseModel):
    """Аргументы диагностики запуска."""

    run_id: str = Field(
        default='',
        max_length=100,
        description='Идентификатор запуска; пусто — последний запуск пользователя.',
    )


class SupportIssueArgs(BaseModel):
    """Аргументы обращения в поддержку: модель задаёт только запуск."""

    run_id: str = Field(
        default='',
        max_length=100,
        description='Запуск для обращения; пусто — последний запуск пользователя.',
    )


class SupportToolset:
    """Реализация инструментов поверх каталога справки и диагностики."""

    def __init__(
        self,
        *,
        diagnostics: SupportDiagnosticsService,
        proposals: ProposalRepositoryPort | None = None,
        journal: WriteOperationJournalPort | None = None,
        publisher: IssuePublisherPort | None = None,
        labels: tuple[str, ...] = (),
        docs: UserDocsService | None = None,
    ) -> None:
        """Сохранить сервисы; issue-инструмент доступен только при полном наборе."""
        self._diagnostics = diagnostics
        self._proposals = proposals
        self._journal = journal
        self._publisher = publisher
        self._labels = labels
        self._docs = docs if docs is not None else UserDocsService(catalog=FileDocsCatalog())

    async def search_product_docs(self, config: RunnableConfig, query: str, limit: int = 5) -> dict[str, Any]:
        """Найти разделы пользовательской справки по запросу."""
        if not _user_id(config):
            return _fail('unauthenticated', 'Не удалось определить пользователя.')
        try:
            results = await asyncio.to_thread(self._docs.search_documents, query, limit)
        except Exception:  # noqa: BLE001 - граница инструмента
            _log.error('поиск по справке не выполнен', exc_info=True)
            return _fail('internal', 'Не удалось прочитать справку.')
        if not results:
            return _ok(
                {'query': query, 'count': 0, 'results': []},
                provenance={'source': 'product_docs'},
                hint=(
                    'Совпадений в справке нет. Не выдумывай страницу: переформулируй запрос '
                    'или предложи открыть docs/user/13-troubleshooting.md.'
                ),
            )
        return _ok(
            {'query': query, 'count': len(results), 'results': results},
            provenance={'source': 'product_docs'},
            hint='Это выдержки из справки; путь страницы можно назвать пользователю.',
        )

    async def get_run_diagnostics(self, config: RunnableConfig, run_id: str = '') -> dict[str, Any]:
        """Вернуть метаданные запуска текущего пользователя."""
        user_id = _user_id(config)
        if not user_id:
            return _fail('unauthenticated', 'Не удалось определить пользователя.')
        current_run_id = _run_id(config)
        requested = str(run_id or '').strip()
        if requested and requested == current_run_id:
            return _fail(
                'invalid_argument',
                'Текущий запуск поддержки нельзя диагностировать: укажите предыдущий запуск.',
                hint='Вызови инструмент без run_id, чтобы получить последний запуск пользователя.',
            )
        try:
            summary = await self._diagnostics.for_user(
                user_id=user_id,
                run_id=requested,
                current_run_id=current_run_id,
            )
        except Exception:  # noqa: BLE001 - граница инструмента
            _log.error('диагностика запуска не прочитана', extra={'run_id': requested}, exc_info=True)
            return _fail('internal', 'Не удалось прочитать диагностику запуска.')
        if summary is None:
            return _fail(
                'not_found',
                'Запуск не найден.',
                hint='Укажи существующий запуск из истории или вызови без run_id.',
            )
        payload = cast('dict[str, Any]', mask_data(summary.as_payload()))
        _log.info(
            'диагностика запуска прочитана',
            extra={
                'user_id': user_id,
                'run_id': current_run_id,
                'requested_run_id': summary.run_id,
                'status': summary.status,
                'count': summary.event_count,
            },
        )
        return _ok(
            payload,
            provenance={'source': 'run_diagnostics', 'run_id': summary.run_id},
            hint='Это метаданные запуска, а не текст диалога и не содержимое пользовательских данных.',
        )

    async def propose_support_issue(  # noqa: PLR0911 - линейная диспетчеризация решения
        self, config: RunnableConfig, run_id: str = ''
    ) -> dict[str, Any]:
        """Создать обращение в GitHub после подтверждения — ровно один раз."""
        user_id = _user_id(config)
        if not user_id:
            return _fail('unauthenticated', 'Не удалось определить пользователя.')
        current_run_id = _run_id(config)
        if not current_run_id:
            return _fail('invalid_argument', 'Инструмент доступен только внутри запуска.')
        proposals = self._proposals
        journal = self._journal
        publisher = self._publisher
        if proposals is None or journal is None or publisher is None:
            return _fail('unavailable', 'Обращения в поддержку не настроены на этом стенде.')
        request = support_issue_request({'run_id': run_id})
        proposal = await proposals.find_by_run(
            run_id=current_run_id,
            proposal_hash=support_issue_hash(request),
        )
        if proposal is None or (proposal.evidence or {}).get('kind') != SUPPORT_ISSUE_SECTION:
            return _fail('not_found', 'Предложение не найдено: подтверждение не инициировано.')
        if proposal.user_id != user_id:
            return _fail('forbidden', 'Предложение принадлежит другому пользователю.')
        if proposal.status is ProposalStatus.PENDING:
            return _fail('approval_pending', 'Ожидается решение пользователя по обращению.', retryable=True)
        if proposal.status is ProposalStatus.REJECTED:
            return _ok(
                {'applied': False, 'status_message': 'Обращение в поддержку отклонено пользователем.'},
                provenance={'source': 'hitl_decision', 'proposal_id': proposal.proposal_id},
            )
        if proposal.status is not ProposalStatus.APPROVED:
            return _fail('not_found', 'Обращение больше не ожидает решения.')
        return await self._publish_once(proposal, journal=journal, publisher=publisher)

    async def _publish_once(  # noqa: C901, PLR0911, PLR0912 - журнал и сеть
        self,
        proposal: Proposal,
        *,
        journal: WriteOperationJournalPort,
        publisher: IssuePublisherPort,
    ) -> dict[str, Any]:
        """Опубликовать issue под журналом `proposal:<id>`; unknown не повторять слепо."""
        evidence = proposal.evidence or {}
        title = str(evidence.get('title') or '')
        body = str(evidence.get('body') or '')
        marker = str(evidence.get('dedup_key') or '')
        raw_labels = evidence.get('labels')
        labels = tuple(str(label) for label in raw_labels) if isinstance(raw_labels, list | tuple) else self._labels
        if not title or not body or not marker:
            return _fail('internal', 'Черновик обращения повреждён: создайте предложение заново.')
        key = f'proposal:{proposal.proposal_id}'
        record = await journal.get(key)
        if record is not None:
            if record.status.value == 'committed':
                return _ok(dict(record.result or {}), provenance={'source': 'hitl_decision', 'operation_id': key})
            if record.status.value == 'unknown':
                found = await self._reconcile(marker=marker, publisher=publisher)
                if found is not None:
                    return await self._commit(proposal, key, found['number'], found['url'], journal=journal)
                return _fail(
                    'unknown_outcome',
                    'Исход обращения неизвестен: проверьте GitHub перед повтором.',
                    retryable=False,
                )
            if record.status.value == 'pending':
                return _fail('operation_in_progress', 'Обращение уже создаётся.', retryable=True)
            return _fail(record.error_code or 'failed', 'Предыдущая попытка обращения завершилась ошибкой.')
        payload = {'run_id': proposal.run_id, 'title': title, 'marker': marker}
        record, created = await journal.begin(
            operation_id=key,
            run_id=proposal.run_id,
            tool_name=PROPOSE_SUPPORT_ISSUE_TOOL,
            payload_hash=payload_hash(payload),
            request=payload,
            now=datetime.now(tz=UTC),
        )
        if not created and record.status.value == 'committed':
            return _ok(dict(record.result or {}), provenance={'source': 'hitl_decision', 'operation_id': key})
        if not created and record.status.value == 'unknown':
            found = await self._reconcile(marker=marker, publisher=publisher)
            if found is not None:
                return await self._commit(proposal, key, found['number'], found['url'], journal=journal)
            return _fail(
                'unknown_outcome',
                'Исход обращения неизвестен: проверьте GitHub перед повтором.',
                retryable=False,
            )
        if not created and record.status.value == 'pending':
            return _fail('operation_in_progress', 'Обращение уже создаётся.', retryable=True)
        if not created:
            return _fail(record.error_code or 'failed', 'Предыдущая попытка обращения завершилась ошибкой.')
        try:
            issue = await publisher.create_issue(title=title, body=body, labels=labels)
        except IssuePublishError as exc:
            if exc.code == 'unknown_outcome':
                await journal.mark_unknown(operation_id=key, now=datetime.now(tz=UTC))
                found = await self._reconcile(marker=marker, publisher=publisher)
                if found is not None:
                    return await self._commit(proposal, key, found['number'], found['url'], journal=journal)
                return _fail('unknown_outcome', exc.message, retryable=False)
            await journal.fail(
                operation_id=key,
                error_code=exc.code,
                error_message=exc.message,
                now=datetime.now(tz=UTC),
            )
            return _fail(exc.code, exc.message, retryable=exc.retryable)
        return await self._commit(proposal, key, issue.number, issue.url, journal=journal)

    async def _reconcile(self, *, marker: str, publisher: IssuePublisherPort) -> dict[str, Any] | None:
        """Найти уже созданный issue по маркеру; сеть/лимит не превращают unknown в success."""
        try:
            issue = await publisher.find_issue(marker=marker)
        except IssuePublishError as exc:
            _log.warning('github: сверка обращения недоступна', extra={'error_type': exc.code})
            return None
        return {'number': issue.number, 'url': issue.url} if issue is not None else None

    async def _commit(
        self,
        proposal: Proposal,
        key: str,
        number: int,
        url: str,
        *,
        journal: WriteOperationJournalPort,
    ) -> dict[str, Any]:
        """Зафиксировать результат и вернуть его модели."""
        result = {
            'applied': True,
            'issue_number': int(number),
            'issue_url': str(url),
            'status_message': 'Обращение создано в GitHub.',
        }
        await journal.commit(operation_id=key, result=result, now=datetime.now(tz=UTC))
        _log.info(
            'обращение в поддержку создано',
            extra={'proposal_id': proposal.proposal_id, 'issue_number': number},
        )
        return _ok(result, provenance={'source': 'hitl_decision', 'operation_id': key})


def build_support_tools(
    *,
    diagnostics: SupportDiagnosticsService,
    proposals: ProposalRepositoryPort | None = None,
    journal: WriteOperationJournalPort | None = None,
    publisher: IssuePublisherPort | None = None,
    labels: tuple[str, ...] = (),
    docs: UserDocsService | None = None,
) -> tuple[StructuredTool, ...]:
    """Собрать инструменты поддержки; issue-инструмент — только при полном наборе."""
    toolset = SupportToolset(
        diagnostics=diagnostics,
        proposals=proposals,
        journal=journal,
        publisher=publisher,
        labels=labels,
        docs=docs,
    )
    tools = [
        StructuredTool.from_function(
            coroutine=toolset.search_product_docs,
            name='search_product_docs',
            description=(
                'Найти раздел пользовательской справки Sisyphus по симптому или вопросу. '
                'Возвращает путь страницы и сниппет; страницы вне docs/user не читает.'
            ),
            args_schema=DocsSearchArgs,
        ),
        StructuredTool.from_function(
            coroutine=toolset.get_run_diagnostics,
            name='get_run_diagnostics',
            description=(
                'Метаданные запуска текущего пользователя: статус, код ошибки, провайдер, модель, '
                'длительность, коды инструментов и бюджетные причины. Без текста диалога. '
                'Пустой run_id — последний запуск пользователя.'
            ),
            args_schema=RunDiagnosticsArgs,
        ),
    ]
    if proposals is not None and journal is not None and publisher is not None:
        tools.append(
            StructuredTool.from_function(
                coroutine=toolset.propose_support_issue,
                name=PROPOSE_SUPPORT_ISSUE_TOOL,
                description=(
                    'Подготовить обращение в GitHub по запуску пользователя. Текст строит сервер; '
                    'создание происходит только после подтверждения человеком.'
                ),
                args_schema=SupportIssueArgs,
            )
        )
    return tuple(tools)
