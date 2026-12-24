"""Изолированный pinned-мост к реестру `HarnessProfile` в `deepagents`.

Публичного API удаления/замены профиля в `deepagents 0.7.53` нет, а снятие
`excluded_tools`/`excluded_middleware` при перерегистрации невозможно через
аддитивный merge. Поэтому код, знающий о приватном `_HARNESS_PROFILES`,
собран в одном месте; остальной harness-слой работает с интерфейсом моста и
не импортирует внутренности библиотеки.

Если pinned-структура изменилась и мост недоступен, вызывающий слой обязан
не считать перерегистрацию применённой (инвалидировать fingerprint) и
залогировать ошибку — молчаливый пропуск оставил бы старые исключения.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from deepagents import HarnessProfile

_log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class HarnessRegistryBridge:
    """Тонкая обёртка над внутренним словарём профилей `deepagents`."""

    registry: dict[str, HarnessProfile]

    def get(self, key: str) -> HarnessProfile | None:
        """Вернуть сохранённый профиль по ключу (для снимка базы)."""
        return self.registry.get(key)

    def restore(self, key: str, profile: HarnessProfile | None) -> None:
        """Вернуть профиль к снимку базы либо удалить ключ, если базы не было."""
        if profile is None:
            self.registry.pop(key, None)
        else:
            self.registry[key] = profile

    def replace_excluded_sets(self, key: str, profile: HarnessProfile) -> bool:
        """Заменить `excluded_tools`/`excluded_middleware` после merge.

        Returns:
            `True`, если профиль найден и наборы приведены к новому значению;
            `False`, если профиль отсутствует в реестре.
        """
        stored = self.registry.get(key)
        if stored is None:
            return False
        updated = stored
        if stored.excluded_tools != profile.excluded_tools:
            updated = replace(updated, excluded_tools=profile.excluded_tools)
        if stored.excluded_middleware != profile.excluded_middleware:
            updated = replace(updated, excluded_middleware=profile.excluded_middleware)
        if updated is not stored:
            self.registry[key] = updated
        return True


def load_harness_registry_bridge() -> HarnessRegistryBridge | None:
    """Загрузить bridge к `_HARNESS_PROFILES` или вернуть `None` при недоступности.

    Импорт приватных символов ленивый и только из разрешённого контрактом
    модуля `deepagents.profiles.harness.harness_profiles` (не `deepagents._*`).
    """
    try:
        from deepagents.profiles.harness.harness_profiles import (  # noqa: PLC0415 - публичного API регистрации-замены нет
            _HARNESS_PROFILES,
            _ensure_harness_profiles_loaded,
        )
    except (ImportError, AttributeError) as exc:
        _log.warning(
            'pinned-мост реестра harness deepagents недоступен',
            extra={'error_type': type(exc).__name__},
        )
        return None
    try:
        _ensure_harness_profiles_loaded()
    except Exception as exc:  # noqa: BLE001 - недоступность библиотеки должна быть видна вызывающему
        _log.warning(
            'не удалось инициализировать реестр harness deepagents',
            extra={'error_type': type(exc).__name__},
        )
        return None
    if not isinstance(_HARNESS_PROFILES, dict):
        _log.warning(
            'реестр harness deepagents имеет неожиданный тип',
            extra={'profile_registry_type': type(_HARNESS_PROFILES).__name__},
        )
        return None
    return HarnessRegistryBridge(_HARNESS_PROFILES)


__all__ = ['HarnessRegistryBridge', 'load_harness_registry_bridge']
