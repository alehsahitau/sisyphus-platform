"""Маскирование секретов и PII: правила и дефолты в коде, переопределения через `MASK_*`.

`MaskingConfig` сознательно не реэкспортируется: `app_config` импортирует
`mask_data`, поэтому пакет маскирования не имеет права тянуть за собой
`src.infrastructure.masking.settings` (он зависит от `BaseAppConfig`) — иначе
импорт конфигурации замкнётся в цикл. Конфиг импортируйте явным путём:
`from src.infrastructure.masking.settings import MaskingConfig`.
"""

from src.infrastructure.masking.masker import (
    Masker,
    get_masker,
    is_sensitive_key,
    mask_data,
    mask_text,
    reset_masker,
)
from src.infrastructure.masking.rules import MaskRule

__all__ = [
    'MaskRule',
    'Masker',
    'get_masker',
    'is_sensitive_key',
    'mask_data',
    'mask_text',
    'reset_masker',
]
