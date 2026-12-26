"""Единый resolver CA-сертификата для probe, exporter'а и preflight.

Приоритет источников: основной путь из конфигурации/основной переменной, затем
стандартная переменная OTLP. Конфликт разных путей и нечитаемость файла —
явная ошибка: проверка коллектора и экспорт не должны молча доверять разным
сертификатам.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

#: Стандартная переменная OTLP-сертификата (не зависит от backend'а).
OTEL_CA_CERTIFICATE_ENV: str = 'OTEL_EXPORTER_OTLP_CERTIFICATE'

#: Имя основного источника CA; задаётся совместимым фасадом при импорте пакета.
_PRIMARY_CA_ENV: str = ''


def configure_primary_ca_env(name: str) -> None:
    """Задать имя основной переменной CA для resolver'а."""
    global _PRIMARY_CA_ENV  # noqa: PLW0603 - совместимая настройка фасада пакета
    _PRIMARY_CA_ENV = name.strip()


@dataclass(frozen=True, slots=True)
class CaCertificateResolution:
    """Результат разрешения CA-сертификата.

    Attributes:
        path: Проверенный путь к CA либо `None`, если сертификат не задан.
        source: Имя переменной-источника.
        error: Код ошибки конфигурации (`conflict`, `missing`, `unreadable`) либо `None`.
        detail: Безопасное описание ошибки без содержимого сертификата.
    """

    path: str | None = None
    source: str | None = None
    error: str | None = None
    detail: str | None = None


def _clean(value: str | None) -> str | None:
    """Вернуть обрезанный непустой путь либо `None`."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _normalized(path: str) -> str:
    """Нормализовать путь для сравнения источников без раскрытия значения."""
    return os.path.normcase(os.path.normpath(path))


def resolve_ca_certificate(
    configured: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    validate: bool = True,
) -> CaCertificateResolution:
    """Разрешить путь к CA и проверить согласованность/читаемость.

    Args:
        configured: Значение поля `ca_certificate`; при `None` читается
            настроенная основная переменная конфигурации коллектора.
        env: Отображение окружения; при `None` используется `os.environ`.
        validate: Проверять существование и читаемость файла.

    Returns:
        Разрешённый путь либо описание ошибки конфигурации.
    """
    source_env = os.environ if env is None else env
    primary_env_name = _PRIMARY_CA_ENV
    primary = _clean(configured) or (_clean(source_env.get(primary_env_name)) if primary_env_name else None)
    otel = _clean(source_env.get(OTEL_CA_CERTIFICATE_ENV))

    if primary is not None and otel is not None and _normalized(primary) != _normalized(otel):
        detail = f'{primary_env_name or "основная переменная"} и {OTEL_CA_CERTIFICATE_ENV} указывают на разные файлы'
        return CaCertificateResolution(error='conflict', detail=detail)

    if primary is None and otel is None:
        return CaCertificateResolution()

    path = primary if primary is not None else otel
    source = (primary_env_name or 'configured') if primary is not None else OTEL_CA_CERTIFICATE_ENV
    if path is None:
        return CaCertificateResolution()
    if validate:
        error = _validate_path(path, source)
        if error is not None:
            return error
    return CaCertificateResolution(path=path, source=source)


def _validate_path(path: str, source: str) -> CaCertificateResolution | None:
    """Проверить, что файл CA существует и читаем; вернуть ошибку либо `None`."""
    if not Path(path).is_file():
        return CaCertificateResolution(
            error='missing',
            source=source,
            detail=f'CA-сертификат коллектора не найден ({source})',
        )
    if not os.access(path, os.R_OK):
        return CaCertificateResolution(
            error='unreadable',
            source=source,
            detail=f'CA-сертификат коллектора нечитаем ({source})',
        )
    return None


__all__ = [
    'OTEL_CA_CERTIFICATE_ENV',
    'CaCertificateResolution',
    'configure_primary_ca_env',
    'resolve_ca_certificate',
]
