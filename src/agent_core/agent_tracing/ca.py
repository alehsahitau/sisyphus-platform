"""Единый resolver CA-сертификата Phoenix для probe, экспортёра и preflight.

Приложение и эксплуатационные скрипты должны доверять одному и тому же файлу:
health-check раньше читал только `PHOENIX_CA_CERTIFICATE`, а OTLP-экспортёр —
ещё и стандартный `OTEL_EXPORTER_OTLP_CERTIFICATE`. Если переменные заданы
разными путями, проверка коллектора и экспорт расходятся, поэтому resolver
явно задаёт приоритет (`PHOENIX_CA_CERTIFICATE`, затем стандартная переменная),
отклоняет конфликт и проверяет читаемость файла.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'OTEL_CA_CERTIFICATE_ENV',
    'PHOENIX_CA_CERTIFICATE_ENV',
    'CaCertificateResolution',
    'resolve_ca_certificate',
]

#: Проектная переменная пути к CA для self-hosted Phoenix.
PHOENIX_CA_CERTIFICATE_ENV: str = 'PHOENIX_CA_CERTIFICATE'

#: Стандартная переменная OTLP-экспортёра с тем же CA.
OTEL_CA_CERTIFICATE_ENV: str = 'OTEL_EXPORTER_OTLP_CERTIFICATE'


@dataclass(frozen=True, slots=True)
class CaCertificateResolution:
    """Результат разрешения CA-сертификата.

    Attributes:
        path: Проверенный путь к CA либо `None`, если сертификат не задан.
        source: Имя переменной-источника (`PHOENIX_CA_CERTIFICATE` или
            `OTEL_EXPORTER_OTLP_CERTIFICATE`).
        error: Код ошибки конфигурации (`conflict`, `missing`, `unreadable`) либо `None`.
        detail: Безопасное описание ошибки для лога/отчёта preflight.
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
    """Нормализовать путь для сравнения двух источников CA без раскрытия значения."""
    return os.path.normcase(os.path.normpath(path))


def resolve_ca_certificate(
    configured: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    validate: bool = True,
) -> CaCertificateResolution:
    """Разрешить путь к CA и проверить его согласованность/читаемость.

    Приоритет источников: значение конфига/`PHOENIX_CA_CERTIFICATE`, затем
    стандартная `OTEL_EXPORTER_OTLP_CERTIFICATE`. Если заданы оба разных пути,
    возвращается ошибка `conflict`: exporter и probe не должны молча доверять
    разным сертификатам.

    Args:
        configured: Значение `PhoenixTracingConfig.ca_certificate`; при `None`
            читается `PHOENIX_CA_CERTIFICATE` из `env`.
        env: Отображение окружения; при `None` используется `os.environ`.
        validate: Проверять существование и читаемость файла.

    Returns:
        Разрешённый путь либо ошибка конфигурации.
    """
    source_env = os.environ if env is None else env
    phoenix = _clean(configured) or _clean(source_env.get(PHOENIX_CA_CERTIFICATE_ENV))
    otel = _clean(source_env.get(OTEL_CA_CERTIFICATE_ENV))

    if phoenix is not None and otel is not None and _normalized(phoenix) != _normalized(otel):
        return CaCertificateResolution(
            error='conflict',
            detail='PHOENIX_CA_CERTIFICATE и OTEL_EXPORTER_OTLP_CERTIFICATE указывают на разные файлы',
        )

    if phoenix is None and otel is None:
        return CaCertificateResolution()

    path = phoenix if phoenix is not None else otel
    source = PHOENIX_CA_CERTIFICATE_ENV if phoenix is not None else OTEL_CA_CERTIFICATE_ENV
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
            detail=f'CA-сертификат Phoenix не найден ({source})',
        )
    if not os.access(path, os.R_OK):
        return CaCertificateResolution(
            error='unreadable',
            source=source,
            detail=f'CA-сертификат Phoenix нечитаем ({source})',
        )
    return None
