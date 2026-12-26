"""PostgreSQL-адаптеры куратора скиллов и durable-предложений."""

from src.infrastructure.persistence.skill_curator.postgres import PostgresSkillCuratorRepository

__all__ = ['PostgresSkillCuratorRepository']
