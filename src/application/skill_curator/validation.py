"""Валидация предложений скилл-куратора и канонический JSON для S3.

Модель не является границей доверия: поля нормализуются тем же контрактом
`UserSkillFields`, `SKILL.md` собирает сервер, сканер инъекций и проверка
секретов выполняются до записи, а JSON-предложение хранит только поля формы,
а не произвольный Markdown или frontmatter.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import fields as dataclass_fields
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from src.application.errors import InvalidCommandError
from src.application.skill_curator.dto import PreparedSkillProposal, SkillProposalPayload
from src.application.user_skills.dto import UserSkillFields, clean_multiline
from src.application.user_skills.render import (
    is_valid_user_skill_slug,
    normalize_user_skill_fields,
    parse_skill_markdown,
    render_skill_markdown,
    slugify_user_skill_name,
)
from src.domain.security import Verdict, contains_secret, scan_text
from src.domain.skill_proposal import (
    SKILL_PROPOSAL_SCHEMA_VERSION,
    SkillProposalKind,
)
from src.domain.user_storage import skill_proposal_object_key

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from uuid import UUID

    from src.application.skill_curator.dto import (
        SkillCuratorAgentDecision,
        SkillCuratorSkill,
    )
    from src.application.skill_curator.policy import SkillCuratorPolicy

__all__ = [
    'MAX_SKILL_RATIONALE_CHARS',
    'SkillCurationValidationError',
    'dedupe_key_for',
    'deserialize_proposal_payload',
    'diff_skill_fields',
    'fields_from_mapping',
    'fields_to_mapping',
    'prepare_skill_proposals',
    'proposal_payload_json',
    'sanitize_rationale',
    'serialize_proposal_payload',
    'validate_proposal_fields',
]

MAX_SKILL_RATIONALE_CHARS = 2000

_FIELD_NAMES = tuple(field.name for field in dataclass_fields(UserSkillFields))
_PAYLOAD_KEYS = frozenset(
    {
        'schema_version',
        'kind',
        'target_skill_id',
        'base_revision',
        'base_fields',
        'proposed_fields',
        'rationale',
        'source_conversation_ids',
    }
)


class SkillCurationValidationError(Exception):
    """Нарушение контракта предложения с безопасным машинным кодом."""

    def __init__(
        self,
        code: str,
        *,
        rule_ids: tuple[str, ...] = (),
        score: float = 0.0,
        verdict: str = '',
    ) -> None:
        """Сохранить код и обезличенные метаданные сканера без содержимого."""
        super().__init__(code)
        self.code = code
        self.rule_ids = rule_ids
        self.score = score
        self.verdict = verdict


def fields_to_mapping(fields: UserSkillFields) -> dict[str, Any]:
    """Сериализовать `UserSkillFields` в JSON-совместимый словарь."""
    return {
        'name': fields.name,
        'description': fields.description,
        'when_to_use': fields.when_to_use,
        'when_not_to_use': fields.when_not_to_use,
        'steps': list(fields.steps),
        'boundaries': fields.boundaries,
        'verification': fields.verification,
    }


def fields_from_mapping(raw: object) -> UserSkillFields:
    """Восстановить поля формы; лишние ключи (`metadata`, `markdown`) запрещены."""
    if not isinstance(raw, Mapping):
        raise SkillCurationValidationError('invalid_payload')
    if set(raw) != set(_FIELD_NAMES):
        raise SkillCurationValidationError('invalid_fields')
    steps = raw.get('steps')
    if not isinstance(steps, (list, tuple)) or not all(isinstance(step, str) for step in steps):
        raise SkillCurationValidationError('invalid_fields')
    remaining: dict[str, str] = {}
    for name in _FIELD_NAMES:
        if name == 'steps':
            continue
        value = raw[name]
        if not isinstance(value, str):
            raise SkillCurationValidationError('invalid_fields')
        remaining[name] = value
    return UserSkillFields(
        name=remaining['name'],
        description=remaining['description'],
        when_to_use=remaining['when_to_use'],
        when_not_to_use=remaining['when_not_to_use'],
        steps=tuple(cast('tuple[str, ...]', tuple(steps))),
        boundaries=remaining['boundaries'],
        verification=remaining['verification'],
    )


def _normalized_or_error(fields: UserSkillFields) -> UserSkillFields:
    """Нормализовать поля и перевести отказ формы в код валидации."""
    if not isinstance(fields, UserSkillFields):
        raise SkillCurationValidationError('invalid_fields')
    try:
        return normalize_user_skill_fields(fields)
    except InvalidCommandError as exc:
        code = 'secret_detected' if 'секрет' in str(exc) else 'invalid_fields'
        raise SkillCurationValidationError(code) from None


def validate_proposal_fields(
    fields: UserSkillFields,
    *,
    skill_id: str,
) -> tuple[UserSkillFields, str]:
    """Нормализовать поля, собрать `SKILL.md`, проверить сканер и roundtrip.

    Returns:
        Канонические поля и отрендированный `SKILL.md`.

    Raises:
        SkillCurationValidationError: Невалидные поля, секрет, инъекция или
            несовпадение roundtrip после серверной сборки.
    """
    normalized = _normalized_or_error(fields)
    if not is_valid_user_skill_slug(skill_id):
        raise SkillCurationValidationError('invalid_slug')
    try:
        rendered = render_skill_markdown(normalized, skill_id)
    except InvalidCommandError as exc:
        code = 'secret_detected' if 'секрет' in str(exc) else 'invalid_fields'
        raise SkillCurationValidationError(code) from None
    result = scan_text(rendered)
    if result.verdict is not Verdict.ALLOW:
        code = 'injection_blocked' if result.verdict is Verdict.BLOCK else 'injection_quarantined'
        raise SkillCurationValidationError(
            code,
            rule_ids=tuple(result.rule_ids),
            score=float(result.score),
            verdict=result.verdict.value,
        )
    try:
        parsed, _description = parse_skill_markdown(skill_id, rendered)
    except InvalidCommandError:
        raise SkillCurationValidationError('roundtrip_mismatch') from None
    if parsed != normalized:
        raise SkillCurationValidationError('roundtrip_mismatch')
    return normalized, rendered


def sanitize_rationale(raw: str) -> str:
    """Очистить rationale от управляющих символов и отклонить секреты/лишнюю длину."""
    if not isinstance(raw, str):
        raise SkillCurationValidationError('invalid_rationale')
    cleaned = clean_multiline(raw).strip()
    if not cleaned:
        raise SkillCurationValidationError('invalid_rationale')
    if len(cleaned) > MAX_SKILL_RATIONALE_CHARS:
        raise SkillCurationValidationError('rationale_too_long')
    if contains_secret(cleaned):
        raise SkillCurationValidationError('secret_detected')
    return cleaned


def _fingerprint(kind: str, target_skill_id: str | None, fields: UserSkillFields) -> str:
    """Вернуть SHA-256 канонического JSON вида, цели и полей."""
    canonical = json.dumps(
        {
            'kind': kind,
            'target_skill_id': target_skill_id,
            'fields': fields_to_mapping(fields),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def dedupe_key_for(
    *,
    kind: str,
    target_skill_id: str | None,
    fields: UserSkillFields,
    slug_hint: str | None = None,
) -> tuple[str, str]:
    """Вернуть `(fingerprint, dedupe_key)` предложения."""
    fingerprint = _fingerprint(kind, target_skill_id, fields)
    scope = target_skill_id or slug_hint or slugify_user_skill_name(fields.name)
    return fingerprint, f'{kind}:{scope}:{fingerprint}'


def _reserved_slug(name: str, reserved_names: Collection[str]) -> bool:
    """Проверить, совпадает ли slug имени с продуктовым зарезервированным."""
    candidate = slugify_user_skill_name(name, fallback_seed='reserved')
    reserved = {str(item).strip().lower() for item in reserved_names if str(item).strip()}
    return candidate in reserved


def prepare_skill_proposals(  # noqa: C901, PLR0912 - явный контекст и ворота валидации
    decision: SkillCuratorAgentDecision,
    *,
    user_id: str,
    job_id: UUID,
    current_skills: Mapping[str, SkillCuratorSkill],
    window_run_ids: Sequence[str],
    policy: SkillCuratorPolicy,
    reserved_names: Collection[str],
    max_skills_per_user: int,
) -> tuple[PreparedSkillProposal, ...]:
    """Провалидировать решение куратора и собрать предложения для фиксации.

    Raises:
        SkillCurationValidationError: Решение, поля, источники или сканер
            нарушили контракт; ничего не записывается.
    """
    if decision.action == 'no_changes':
        if decision.proposals:
            raise SkillCurationValidationError('invalid_decision')
        return ()
    if decision.action != 'propose' or not decision.proposals:
        raise SkillCurationValidationError('invalid_decision')
    if len(decision.proposals) > policy.max_per_job:
        raise SkillCurationValidationError('too_many_proposals')
    allowed_runs = set(window_run_ids)
    seen_targets: set[str] = set()
    seen_dedupe: set[str] = set()
    created_count = 0
    prepared: list[PreparedSkillProposal] = []
    for item in decision.proposals:
        if item.action not in {SkillProposalKind.CREATE.value, SkillProposalKind.UPDATE.value}:
            raise SkillCurationValidationError('invalid_action')
        if item.action == SkillProposalKind.CREATE.value:
            if item.target_skill_id is not None:
                raise SkillCurationValidationError('invalid_target')
            if created_count + len(current_skills) >= max_skills_per_user:
                raise SkillCurationValidationError('skill_limit')
            created_count += 1
            if _reserved_slug(item.fields.name, reserved_names):
                raise SkillCurationValidationError('reserved_name')
            preview_skill_id = slugify_user_skill_name(item.fields.name, fallback_seed=str(job_id))
            base_revision = None
            base_fields = None
        else:
            target = item.target_skill_id
            if target is None or not is_valid_user_skill_slug(target):
                raise SkillCurationValidationError('invalid_target')
            if target not in current_skills:
                raise SkillCurationValidationError('target_missing')
            if target in seen_targets:
                raise SkillCurationValidationError('duplicate_target')
            seen_targets.add(target)
            current = current_skills[target]
            preview_skill_id = target
            base_revision = current.revision
            base_fields = current.fields
        normalized, rendered = validate_proposal_fields(item.fields, skill_id=preview_skill_id)
        if item.action == SkillProposalKind.UPDATE.value and base_fields is not None and normalized == base_fields:
            raise SkillCurationValidationError('no_change_proposal')
        rationale = sanitize_rationale(item.rationale)
        sources = _validated_sources(item.source_conversation_ids, allowed_runs, policy.max_sources)
        fingerprint, dedupe_key = dedupe_key_for(
            kind=item.action,
            target_skill_id=item.target_skill_id,
            fields=normalized,
            slug_hint=preview_skill_id,
        )
        if dedupe_key in seen_dedupe:
            raise SkillCurationValidationError('duplicate_proposal')
        seen_dedupe.add(dedupe_key)
        proposal_id = uuid4()
        prepared.append(
            PreparedSkillProposal(
                proposal_id=proposal_id,
                kind=item.action,
                target_skill_id=item.target_skill_id,
                base_revision=base_revision,
                base_fields=base_fields,
                proposed_fields=normalized,
                rationale=rationale,
                source_conversation_ids=sources,
                proposed_fingerprint=fingerprint,
                dedupe_key=dedupe_key,
                object_key=skill_proposal_object_key(user_id, proposal_id),
                rationale_chars=len(rationale),
                preview_skill_id=preview_skill_id,
                rendered_preview=rendered,
            )
        )
    return tuple(prepared)


def _validated_sources(
    raw: Sequence[str],
    allowed_runs: set[str],
    max_sources: int,
) -> tuple[str, ...]:
    """Проверить источники: строки, уникальность, подмножество окна и лимит."""
    sources: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise SkillCurationValidationError('invalid_sources')
        value = item.strip()
        if value in seen:
            continue
        if value not in allowed_runs:
            raise SkillCurationValidationError('invalid_sources')
        seen.add(value)
        sources.append(value)
    if len(sources) > max_sources:
        raise SkillCurationValidationError('too_many_sources')
    return tuple(sources)


def serialize_proposal_payload(payload: SkillProposalPayload) -> str:
    """Сериализовать JSON-предложение канонически (без произвольного Markdown)."""
    document = {
        'schema_version': payload.schema_version,
        'kind': payload.kind,
        'target_skill_id': payload.target_skill_id,
        'base_revision': payload.base_revision,
        'base_fields': fields_to_mapping(payload.base_fields) if payload.base_fields is not None else None,
        'proposed_fields': fields_to_mapping(payload.proposed_fields),
        'rationale': payload.rationale,
        'source_conversation_ids': list(payload.source_conversation_ids),
    }
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def proposal_payload_json(payload: SkillProposalPayload) -> str:
    """Псевдоним сериализации payload для читаемости вызовов."""
    return serialize_proposal_payload(payload)


def deserialize_proposal_payload(raw: str) -> SkillProposalPayload:
    """Разобрать JSON-предложение и отклонить лишние ключи/неверную схему."""
    try:
        document = json.loads(raw)
    except TypeError, ValueError:
        raise SkillCurationValidationError('invalid_payload') from None
    if not isinstance(document, dict) or set(document) != _PAYLOAD_KEYS:
        raise SkillCurationValidationError('invalid_payload')
    if document.get('schema_version') != SKILL_PROPOSAL_SCHEMA_VERSION:
        raise SkillCurationValidationError('unsupported_schema')
    kind = document.get('kind')
    target = document.get('target_skill_id')
    if kind not in {SkillProposalKind.CREATE.value, SkillProposalKind.UPDATE.value}:
        raise SkillCurationValidationError('invalid_payload')
    if kind == SkillProposalKind.CREATE.value and target is not None:
        raise SkillCurationValidationError('invalid_target')
    if kind == SkillProposalKind.UPDATE.value and (not isinstance(target, str) or not is_valid_user_skill_slug(target)):
        raise SkillCurationValidationError('invalid_target')
    base_revision = document.get('base_revision')
    if base_revision is not None and not isinstance(base_revision, str):
        raise SkillCurationValidationError('invalid_payload')
    raw_base = document.get('base_fields')
    base_fields = None if raw_base is None else fields_from_mapping(raw_base)
    proposed_fields = fields_from_mapping(document.get('proposed_fields'))
    rationale_raw = document.get('rationale')
    rationale = sanitize_rationale(rationale_raw if isinstance(rationale_raw, str) else '')
    sources_raw = document.get('source_conversation_ids')
    if not isinstance(sources_raw, list) or not all(isinstance(item, str) for item in sources_raw):
        raise SkillCurationValidationError('invalid_payload')
    return SkillProposalPayload(
        schema_version=SKILL_PROPOSAL_SCHEMA_VERSION,
        kind=str(kind),
        target_skill_id=cast('str | None', target),
        base_revision=cast('str | None', base_revision),
        base_fields=base_fields,
        proposed_fields=proposed_fields,
        rationale=rationale,
        source_conversation_ids=tuple(sources_raw),
    )


def diff_skill_fields(
    base: UserSkillFields | None,
    proposed: UserSkillFields,
) -> tuple[tuple[str, str, str], ...]:
    """Вернуть список изменённых полей `(поле, до, после)` для UI-diff."""
    base_map = fields_to_mapping(base) if base is not None else {}
    proposed_map = fields_to_mapping(proposed)
    changes: list[tuple[str, str, str]] = []
    for name in _FIELD_NAMES:
        before_value = base_map.get(name, '')
        after_value = proposed_map.get(name, '')
        before = _display_value(before_value)
        after = _display_value(after_value)
        if before != after:
            changes.append((name, before, after))
    return tuple(changes)


def _display_value(value: object) -> str:
    """Представить значение поля строкой для diff."""
    if isinstance(value, list):
        return '\n'.join(str(item) for item in value)
    return str(value)
