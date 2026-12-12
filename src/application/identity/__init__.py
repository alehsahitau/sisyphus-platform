"""Identity capability: DTO, порты и сценарии аутентификации, выбора агента и удаления данных.

Модули импортируются напрямую (`src.application.identity.auth` и т.п.);
пакет не реэкспортирует их, чтобы не создавать циклы между `auth`,
`selection` и `data_lifecycle`.
"""

__all__: list[str] = []
