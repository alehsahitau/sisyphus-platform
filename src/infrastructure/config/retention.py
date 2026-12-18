"""Сроки хранения, которые пользователь видит в интерфейсе.

Значения — те же метки, что в `db/catalog.toml`; contract-тест сверяет каждую
запись с каталогом, поэтому текст в «Настройках» не может разойтись с реальной
политией удаления. Здесь только пользовательские формулировки: сроки задаёт
каталог, а не UI.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ['RETENTION_LABELS', 'RETENTION_NOTES', 'RetentionNote', 'retention_summary']


#: Метка срока из каталога → человекочитаемая подпись.
RETENTION_LABELS: dict[str, str] = {
    'account': 'до удаления аккаунта',
    'account + 30 days after revoke': 'до удаления аккаунта + 30 дней после отзыва',
    'conversation': 'до удаления разговора',
    'run': 'до терминала запуска',
    '1 day after run': 'сутки после терминала запуска',
    '6 months': '6 месяцев',
    '180 days': '180 дней',
    '90 days': '90 дней',
    '30 days': '30 дней',
    '7 days after deletion': '7 дней после удаления',
    '1 day after expiry': 'сутки после истечения',
    'ttl': 'до истечения TTL',
    'lifetime': 'постоянно',
    'retained': 'переживает удаление аккаунта',
}


@dataclass(frozen=True, slots=True)
class RetentionNote:
    """Производные данные, которые остаются после удаления аккаунта.

    Attributes:
        label: Пользовательское название данных.
        table: Таблица каталога, задающая срок.
        retention: Метка срока; должна совпадать с каталогом.
    """

    label: str
    table: str
    retention: str


#: Порядок строк в предупреждении об удалении аккаунта. Каждая пара проверяется
#: contract-тестом против `db/catalog.toml`.
RETENTION_NOTES: tuple[RetentionNote, ...] = (
    RetentionNote('история сообщений', 'app.messages', '6 months'),
    RetentionNote('журнал запусков', 'app.run_events', '30 days'),
    RetentionNote('чекпоинты LangGraph', 'langgraph.checkpoints', '6 months'),
    RetentionNote('решения по правкам', 'app.proposals', '180 days'),
)


def retention_summary() -> str:
    """Собрать фразу для карточки удаления аккаунта из каталога и подписей."""
    return ', '.join(f'{note.label} — {RETENTION_LABELS[note.retention]}' for note in RETENTION_NOTES)
