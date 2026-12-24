"""Единый контракт корреляционных полей логов и метаданных спанов.

Корреляционные ключи (`session_id`, `thread_id`, `user_id`, `run_id`,
`conversation_id`, `worker_id`, `agent`) не являются секретами по имени, но их
строковые значения всё равно проверяются контент-правилами `mask_text`. Общий
модуль держит один набор ключей и одно правило маскирования metadata, чтобы
логи, контекст спанов и `MaskingSpanExporter` не расходились в списке полей.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from src.infrastructure.masking.masker import mask_data, mask_text

__all__ = [
    'CORRELATION_KEYS',
    'mask_json_metadata_preserving_correlation',
    'mask_mapping_preserving_correlation',
]

#: Ключи корреляции запуска/сессии: не маскируются как секреты по имени ключа,
#: но их строковые значения проходят контент-правила `mask_text`.
CORRELATION_KEYS: frozenset[str] = frozenset(
    {'session_id', 'thread_id', 'user_id', 'run_id', 'conversation_id', 'worker_id', 'agent'}
)


def mask_mapping_preserving_correlation(data: Mapping[str, Any]) -> dict[str, Any]:
    """Замаскировать словарь, сохранив имена и строковые значения корреляционных ключей.

    Секретные имена ключей и содержимое значений не теряются: корреляционные поля
    исключаются только из проверки «секретного имени ключа», а их строковые
    значения всё равно проходят `mask_text` (PII/токен внутри идентификатора
    будет заменён заглушкой).

    Args:
        data: Исходное отображение полей лога или metadata.

    Returns:
        Новый словарь с замаскированными значениями.
    """
    non_correlation = {key: value for key, value in data.items() if key not in CORRELATION_KEYS}
    masked = mask_data(non_correlation)
    result: dict[str, Any] = dict(masked) if isinstance(masked, Mapping) else dict(non_correlation)
    for key in CORRELATION_KEYS:
        if key in data:
            value = data[key]
            result[key] = mask_text(value) if isinstance(value, str) else value
    return result


def mask_json_metadata_preserving_correlation(raw_metadata: str) -> str:
    """Замаскировать JSON-строку metadata спана, сохранив корреляционные поля.

    `MaskingSpanExporter` передаёт metadata строкой JSON; обычный `mask_text`
    заменил бы имя ключа `user_id`/`run_id` на `<SECRET>` из-за подстроки `id`/
    `token`. Разбор и повторная сериализация сохраняют имена корреляционных
    ключей, маскируя остальные поля и строковые значения контент-правилами.

    Args:
        raw_metadata: Сериализованный JSON-объект metadata.

    Returns:
        JSON-строка с замаскированными значениями; невалидный JSON маскируется
        целиком.
    """
    try:
        parsed = json.loads(raw_metadata)
    except Exception:  # noqa: BLE001 - широкий перехват на границе адаптера
        return mask_text(raw_metadata)
    if not isinstance(parsed, dict):
        return mask_text(raw_metadata)
    return json.dumps(mask_mapping_preserving_correlation(parsed), ensure_ascii=False)
