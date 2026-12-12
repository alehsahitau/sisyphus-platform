"""Memory capability: DTO, порты, сценарии и извлечение памяти.

Модули импортируются напрямую (`src.application.memory.service` и т.п.);
пакет не реэкспортирует их, чтобы не создавать циклы между `jobs`, `service`
и `extraction`.
"""

__all__: list[str] = []
