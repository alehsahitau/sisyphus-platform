"""Хранение целей и проверка их артефактов."""

from src.infrastructure.persistence.goals.artifact import FailClosedGoalArtifactAdapter
from src.infrastructure.persistence.goals.postgres import PostgresGoalRepository

__all__ = ['FailClosedGoalArtifactAdapter', 'PostgresGoalRepository']
