"""Выбор нейтральной конфигурации наблюдаемости и перевод legacy Phoenix.

Пока в источниках нет ни одного ключа `OBSERVABILITY_*`, старые `PHOENIX_*`,
`config/tracing.toml` и профильные оверлеи транслируются в Phoenix-секцию
нейтрального конфига. Явная нейтральная конфигурация всегда сильнее legacy:
ошибка в `OBSERVABILITY_*` не откатывается к Phoenix.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from dotenv import dotenv_values

from src.infrastructure.config.env import resolve_env_files
from src.infrastructure.config.observability import (
    ObservabilityConfig,
    PhoenixSection,
    PhoenixTracingConfig,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from src.infrastructure.config.app_config import Environment


def neutral_env_present(env: Mapping[str, str]) -> bool:
    """Вернуть `True`, если в снимке env есть хотя бы один ключ `OBSERVABILITY_*`."""
    return any(str(key).strip().upper().startswith('OBSERVABILITY_') for key in env)


def _dotenv_paths() -> tuple[Path, ...]:
    """Перечислить dotenv-файлы наблюдаемости теми же правилами, что `BaseAppConfig`."""
    if not ObservabilityConfig.env_files:
        return ()
    if not ObservabilityConfig.use_profile_env_files:
        return tuple(
            path
            for name in ObservabilityConfig.env_files
            if (path := ObservabilityConfig.env_base_dir / name).is_file()
        )
    return resolve_env_files(
        ObservabilityConfig.current_profile(),
        base_dir=ObservabilityConfig.env_base_dir,
    )


def _neutral_sources_present() -> bool:
    """Проверить `OBSERVABILITY_*` в процессе и dotenv-источниках класса."""
    if neutral_env_present(os.environ):
        return True
    for path in _dotenv_paths():
        values = dotenv_values(path)
        if any(
            value is not None and str(key).strip().upper().startswith('OBSERVABILITY_') for key, value in values.items()
        ):
            return True
    return False


def observability_config_from_legacy_phoenix(legacy: PhoenixTracingConfig) -> ObservabilityConfig:
    """Собрать нейтральный конфиг из совместимого `PhoenixTracingConfig`."""
    return ObservabilityConfig(
        app_env=legacy.app_env,
        enabled=legacy.enabled,
        backend='phoenix',
        required=legacy.required,
        batch=legacy.batch,
        batch_schedule_delay_ms=legacy.batch_schedule_delay_ms,
        flush_timeout_ms=legacy.flush_timeout_ms,
        periodic_flush_interval_ms=legacy.periodic_flush_interval_ms,
        capture_content=legacy.capture_content,
        mask_spans=legacy.mask_spans,
        auto_instrument=legacy.auto_instrument,
        instrument_langchain=legacy.instrument_langchain,
        quiet_exporter_logs=legacy.quiet_exporter_logs,
        exporter_loggers=legacy.exporter_loggers,
        exporter_log_level=legacy.exporter_log_level,
        probe=legacy.probe,
        probe_timeout=legacy.probe_timeout,
        readiness_attempts=legacy.readiness_attempts,
        service_name=legacy.service_name,
        phoenix=PhoenixSection(
            collector_endpoint=legacy.collector_endpoint,
            traces_path=legacy.traces_path,
            health_path=legacy.health_path,
            protocol=legacy.protocol,
            default_grpc_port=legacy.default_grpc_port,
            grpc_port=legacy.grpc_port,
            project_name=legacy.project_name,
            api_key=legacy.api_key,
            ca_certificate=legacy.ca_certificate,
            headers=legacy.headers,
            autostart=legacy.autostart,
            autostart_port=legacy.autostart_port,
            feedback_annotations_enabled=legacy.feedback_annotations_enabled,
        ),
    )


def resolve_observability_config_from_mapping(
    env: Mapping[str, str],
    *,
    app_env: Environment | str | None = None,
) -> ObservabilityConfig:
    """Собрать нейтральный конфиг из снимка env с legacy-фолбэком Phoenix."""
    normalized = {str(key).strip().upper(): value for key, value in env.items()}
    if neutral_env_present(normalized):
        return ObservabilityConfig.from_env_mapping(normalized, app_env=app_env)
    legacy = PhoenixTracingConfig.from_env_mapping(normalized, app_env=app_env)
    return observability_config_from_legacy_phoenix(legacy)


def resolve_observability_config() -> ObservabilityConfig:
    """Загрузить действующую нейтральную конфигурацию процесса."""
    if _neutral_sources_present():
        return ObservabilityConfig.load()
    return observability_config_from_legacy_phoenix(PhoenixTracingConfig.load())


__all__ = [
    'neutral_env_present',
    'observability_config_from_legacy_phoenix',
    'resolve_observability_config',
    'resolve_observability_config_from_mapping',
]
