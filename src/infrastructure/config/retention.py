"""Метаданные сроков хранения, которые показывает раздел «Настройки».

Здесь нет пользовательских текстов: записи содержат стабильные ключи каталога
i18n и метки `db/catalog.toml`. Подписи и форматирование принадлежат UI
(`src/ui_reflex`), поэтому русские фразы не зашиты в инфраструктурном конфиге.
Contract-тест сверяет каждую запись с каталогом, i18n-тест — наличие ключей.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ['RETENTION_DURATION_KEYS', 'RETENTION_NOTES', 'RetentionNote']


@dataclass(frozen=True, slots=True)
class RetentionNote:
    """Производные данные, которые остаются после удаления аккаунта.

    Attributes:
        label_key: Ключ подписи данных в каталоге i18n (`config/i18n/*.toml`).
        table: Таблица каталога, задающая срок.
        retention: Метка срока; должна совпадать с каталогом.
    """

    label_key: str
    table: str
    retention: str


#: Метка срока из каталога → ключ подписи в каталоге i18n.
RETENTION_DURATION_KEYS: dict[str, str] = {
    '6 months': 'settings.retention_6_months',
    '30 days': 'settings.retention_30_days',
    '180 days': 'settings.retention_180_days',
}

#: Порядок строк в предупреждении об удалении аккаунта. Каждая пара проверяется
#: contract-тестом против `db/catalog.toml`.
RETENTION_NOTES: tuple[RetentionNote, ...] = (
    RetentionNote('settings.retention_messages', 'app.messages', '6 months'),
    RetentionNote('settings.retention_run_events', 'app.run_events', '30 days'),
    RetentionNote('settings.retention_checkpoints', 'langgraph.checkpoints', '6 months'),
    RetentionNote('settings.retention_proposals', 'app.proposals', '180 days'),
)
