"""Runs capability: DTO, порты, координатор, worker, запросы и жизненный цикл.

Модули импортируются напрямую (`src.application.runs.coordinator` и т.п.);
пакет не реэкспортирует их, чтобы не создавать циклы между `coordinator`,
`worker` и `lifecycle`.
"""

__all__: list[str] = []
