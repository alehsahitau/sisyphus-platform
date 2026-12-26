"""Доменные ключи S3 для куратора скиллов: история, staging и предложения."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

from src.domain.user_storage import (
    skill_history_object_key,
    skill_history_prefix,
    skill_history_revision_prefix,
    skill_proposal_object_key,
    skill_staging_job_prefix,
    skill_staging_object_key,
    user_skill_proposals_prefix,
    user_skills_history_prefix,
    user_skills_staging_prefix,
)


def test_skill_curator_keys_live_under_user_prefix() -> None:
    """Все ключи куратора скиллов лежат под `users/<id>/` и пригодны для удаления аккаунта."""
    user = 'u-1'
    proposal_id = '11111111-2222-3333-4444-555555555555'
    job_id = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
    revision = 'a' * 64

    assert user_skills_history_prefix(user) == 'users/u-1/skills_history/'
    assert skill_history_prefix(user, 'plan-reliza') == 'users/u-1/skills_history/plan-reliza/'
    assert (
        skill_history_revision_prefix(user, 'plan-reliza', revision)
        == f'users/u-1/skills_history/plan-reliza/{revision}/'
    )
    assert (
        skill_history_object_key(user, 'plan-reliza', revision)
        == f'users/u-1/skills_history/plan-reliza/{revision}/SKILL.md'
    )
    assert user_skills_staging_prefix(user) == 'users/u-1/skills_staging/'
    assert skill_staging_job_prefix(user, job_id) == f'users/u-1/skills_staging/{job_id}/'
    assert skill_staging_object_key(user, job_id, f'{proposal_id}.json') == (
        f'users/u-1/skills_staging/{job_id}/{proposal_id}.json'
    )
    assert user_skill_proposals_prefix(user) == 'users/u-1/skill_proposals/'
    assert skill_proposal_object_key(user, proposal_id) == f'users/u-1/skill_proposals/{proposal_id}.json'


@pytest.mark.parametrize(
    ('func', 'args'),
    [
        (skill_history_prefix, ('u', '../escape')),
        (skill_history_revision_prefix, ('u', 'plan', 'a/b')),
        (skill_proposal_object_key, ('u', '../x')),
        (skill_staging_job_prefix, ('u', 'a/b')),
        (skill_staging_object_key, ('u', 'job', 'a/b')),
    ],
)
def test_skill_curator_keys_reject_unsafe_segments(func: Callable[..., str], args: tuple[str, ...]) -> None:
    """Слэши, обход пути и недопустимые slug отклоняются до сборки ключа."""
    with pytest.raises(ValueError, match=r'сегмент|символ'):
        func(*args)
