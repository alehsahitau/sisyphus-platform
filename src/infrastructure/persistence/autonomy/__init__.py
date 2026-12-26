"""PostgreSQL-адаптеры AdaptiveAutonomy: настройки режима и сводка расходов."""

from src.infrastructure.persistence.autonomy.postgres import PostgresUserAutonomySettingsRepository
from src.infrastructure.persistence.autonomy.spend_postgres import PostgresUserSpendRepository

__all__ = ['PostgresUserAutonomySettingsRepository', 'PostgresUserSpendRepository']
