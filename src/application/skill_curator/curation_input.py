"""Сборка ограниченного окна входа куратора скиллов: скиллы, run'ы и продукт."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.application.memory_workspace.curation_input import conversation_chars, truncate_messages
from src.application.memory_workspace.dto import (
    MemoryCurationConversation,
    MemoryCurationMessage,
    MemoryCurationRun,
)
from src.application.skill_curator.dto import SkillCuratorRequest, SkillCuratorSkill
from src.application.skill_curator.validation import SkillCurationValidationError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from src.application.memory_workspace.policy import FileMemoryPolicy
    from src.application.memory_workspace.ports import MemoryProductMemoryPort
    from src.application.skill_curator.dto import SkillCurationJob, SkillCuratorState
    from src.application.skill_curator.ports import SkillCuratorRepositoryPort
    from src.application.user_skills.dto import UserSkillFields, UserSkillView
    from src.application.user_skills.service import UserSkillsService

__all__ = ['SkillCurationInput', 'collect_skill_curation_input']

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SkillCurationInput:
    """Собранное окно входа и цели фиксации задачи куратора скиллов."""

    request: SkillCuratorRequest
    current_skills: dict[str, SkillCuratorSkill]
    runs: list[MemoryCurationRun]
    watermark_at: datetime | None
    watermark_id: str | None


def _fields_cost(fields: UserSkillFields) -> int:
    """Оценить размер полей скилла для бюджета входа куратора."""
    steps = sum(len(step) for step in fields.steps)
    return (
        len(fields.name)
        + len(fields.description)
        + len(fields.when_to_use)
        + len(fields.when_not_to_use)
        + steps
        + len(fields.boundaries)
        + len(fields.verification)
        + 64
    )


def _collect_product_memory(
    policy: FileMemoryPolicy,
    product_memory: MemoryProductMemoryPort | None,
    *,
    used: int,
    max_chars: int,
) -> tuple[dict[str, str], int]:
    """Добавить read-only продуктовую память в пределах бюджета."""
    if not policy.product_memory_active or product_memory is None:
        return {}, used
    try:
        files_map = product_memory.load_files()
    except Exception as exc:  # noqa: BLE001 - справочник необязателен для курации
        _log.warning(
            'продуктовая память недоступна для куратора скиллов',
            extra={'error_type': type(exc).__name__},
        )
        return {}, used
    product: dict[str, str] = {}
    for name in sorted(files_map):
        text = files_map[name]
        cost = len(name) + len(text) + 16
        if used + cost > max_chars:
            break
        product[name] = text
        used += cost
    return product, used


async def _collect_conversations(
    repository: SkillCuratorRepositoryPort,
    user_id: str,
    runs: Sequence[MemoryCurationRun],
    *,
    used: int,
    max_chars: int,
) -> tuple[tuple[MemoryCurationConversation, ...], list[MemoryCurationRun], int]:
    """Собрать run'ы с сообщениями user + финальный assistant в пределах бюджета."""
    if not runs:
        return (), [], used
    messages = await repository.list_curation_messages(
        user_id=user_id,
        run_ids=[run.run_id for run in runs],
    )
    grouped: dict[str, list[MemoryCurationMessage]] = {}
    for message in messages:
        grouped.setdefault(message.run_id, []).append(message)
    conversations: list[MemoryCurationConversation] = []
    included: list[MemoryCurationRun] = []
    for run in runs:
        run_messages = tuple(grouped.get(run.run_id, ()))
        cost = conversation_chars(run_messages)
        if used + cost > max_chars:
            remaining = max_chars - used
            if conversations:
                break
            truncated = truncate_messages(run_messages, remaining - 64)
            conversations.append(
                MemoryCurationConversation(run_id=run.run_id, created_at=run.created_at, messages=truncated)
            )
            included.append(run)
            break
        conversations.append(
            MemoryCurationConversation(run_id=run.run_id, created_at=run.created_at, messages=run_messages)
        )
        included.append(run)
        used += cost
    return tuple(conversations), included, used


def _next_watermark(
    state: SkillCuratorState,
    included_runs: Sequence[MemoryCurationRun],
) -> tuple[datetime | None, str | None]:
    """Сдвинуть watermark только на фактически вошедшие в окно run'ы."""
    if included_runs:
        last = included_runs[-1]
        return last.created_at, last.run_id
    return state.last_curated_run_created_at, state.last_curated_run_id


async def collect_skill_curation_input(
    *,
    repository: SkillCuratorRepositoryPort,
    skills: UserSkillsService,
    product_memory: MemoryProductMemoryPort | None,
    job: SkillCurationJob,
    state: SkillCuratorState,
    policy: FileMemoryPolicy,
    now: datetime,
) -> SkillCurationInput:
    """Собрать текущие скиллы, разговоры и watermark в бюджете входа.

    Raises:
        SkillCurationValidationError: Скиллы не помещаются в бюджет входа.
    """
    max_chars = policy.curator_max_input_chars
    views: list[UserSkillView] = await skills.list_skills(job.user_id)
    current_skills: dict[str, SkillCuratorSkill] = {}
    used = 0
    for view in views:
        used += _fields_cost(view.fields)
        if used > max_chars:
            raise SkillCurationValidationError('input_too_large')
        current_skills[view.skill_id] = SkillCuratorSkill(
            skill_id=view.skill_id,
            revision=view.revision,
            fields=view.fields,
        )
    product, used = _collect_product_memory(policy, product_memory, used=used, max_chars=max_chars)
    upper_bound = job.window_upper_bound or now
    runs = await repository.list_runs_for_curation(
        user_id=job.user_id,
        after_created_at=state.last_curated_run_created_at,
        after_run_id=state.last_curated_run_id or '',
        upper_bound=upper_bound,
        limit=policy.curator_batch_runs,
    )
    conversations, included_runs, _used = await _collect_conversations(
        repository,
        job.user_id,
        runs,
        used=used,
        max_chars=max_chars,
    )
    watermark_at, watermark_id = _next_watermark(state, included_runs)
    skill_policy = policy.skill_curator_policy
    request = SkillCuratorRequest(
        job_id=job.job_id,
        current_skills=tuple(current_skills.values()),
        conversations=conversations,
        product_memory=product,
        max_sources=skill_policy.max_sources,
        max_proposals=skill_policy.max_per_job,
    )
    return SkillCurationInput(
        request=request,
        current_skills=current_skills,
        runs=included_runs,
        watermark_at=watermark_at,
        watermark_id=watermark_id,
    )
