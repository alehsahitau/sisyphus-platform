"""Серверный черновик обращения в поддержку: текст issue строит не модель."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.approvals.dto import ProposalDraft
from src.application.approvals.proposal_service import (
    SUPPORT_ISSUE_SECTION,
    support_issue_hash,
    support_issue_request,
)
from src.infrastructure.masking import mask_data

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.application.support.diagnostics import RunDiagnostics, SupportDiagnosticsService
    from src.infrastructure.config.support import SupportConfig

__all__ = ['SupportProposalGateway']

#: Пределы, которые GitHub принимает без усечения.
_MAX_TITLE = 120
_MAX_BODY = 20_000


class SupportProposalGateway:
    """Строит карточку обращения из диагностики запуска и конфигурации репозитория."""

    def __init__(self, *, diagnostics: SupportDiagnosticsService, config: SupportConfig) -> None:
        """Сохранить источник диагностики и адрес репозитория."""
        self._diagnostics = diagnostics
        self._config = config

    async def build_support_issue(self, *, user_id: str, args: Mapping[str, object]) -> ProposalDraft | None:
        """Вернуть черновик обращения либо `None`, если запуск не принадлежит пользователю."""
        run_id = str(args.get('run_id') or '').strip()
        summary = await self._diagnostics.for_user(user_id=user_id, run_id=run_id)
        if summary is None:
            return None
        dedup_key = uuid4().hex[:16]
        title = _title(summary)
        body = mask_data(_body(summary, dedup_key))
        request = support_issue_request(args)
        return ProposalDraft(
            section=SUPPORT_ISSUE_SECTION,
            before_text='',
            after_text=str(body)[:_MAX_BODY],
            rationale=title,
            base_version=0,
            proposal_hash=support_issue_hash(request),
            evidence={
                'kind': SUPPORT_ISSUE_SECTION,
                'run_id': summary.run_id,
                'title': title,
                'body': str(body)[:_MAX_BODY],
                'labels': list(self._config.github.labels),
                'repo': self._config.github.repo,
                'dedup_key': dedup_key,
            },
        )


def _title(summary: RunDiagnostics) -> str:
    """Заголовок из статуса, агента и причины; без пользовательского текста."""
    reason = summary.error_code or summary.degraded_reason or 'без кода'
    agent = summary.agent_id or 'agent'
    return f'[{summary.status}] {agent}: {reason}'[:_MAX_TITLE]


def _body(summary: RunDiagnostics, dedup_key: str) -> str:
    """Markdown-тело issue: только метаданные запуска и маркер дедупликации."""
    lines = [
        f'<!-- sisyphus-op:{dedup_key} -->',
        '## Обращение из Sisyphus',
        '',
        f'- Запуск: `{summary.run_id}`',
        f'- Статус: `{summary.status}`',
        f'- Агент: `{summary.agent_id}`',
        f'- Провайдер: `{summary.provider or "default"}`',
        f'- Модель: `{summary.model or "default"}`',
        f'- Длительность: `{summary.duration_sec if summary.duration_sec is not None else "unknown"}`',
        f'- Код ошибки: `{summary.error_code or "none"}`',
        f'- Причина деградации: `{summary.degraded_reason or "none"}`',
    ]
    if summary.error_message:
        lines.append(f'- Сообщение: {summary.error_message}')
    if summary.tool_starts:
        lines.extend(['', '### Инструменты', '', f'- Запуски: `{summary.tool_starts}`'])
    if summary.tool_errors:
        lines.append(f'- Ошибки: `{summary.tool_errors}`')
    lines.extend(
        [
            '',
            '### Что проверить',
            '',
            'Запуск завершился не так, как ожидал пользователь. Текст диалога и данные профиля',
            'в обращение не передавались. Для воспроизведения используйте `run_id` и код ошибки.',
        ]
    )
    return '\n'.join(lines)
