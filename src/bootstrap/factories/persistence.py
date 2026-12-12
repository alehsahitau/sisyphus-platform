"""Стартовая maintenance-обвязка и provisioning поверх готового контейнера.

Адаптеры выбраны до сборки контейнера; здесь остаются bootstrap-пользователь,
reconcile/TTL, memory jobs и разрешение режима исполнения.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, cast

from src.infrastructure.config.app_config import TRUTHY_VALUES, Environment, detect_profile
from src.infrastructure.logging import get_logger
from src.infrastructure.persistence import (
    PostgresUserRepository,
)

if TYPE_CHECKING:
    from src.agent_core.persistence import PersistenceHandle
    from src.bootstrap.container import AppContainer
    from src.domain.entities import User

_log = get_logger(__name__)


async def assert_no_public_langgraph_copies(handle: PersistenceHandle) -> None:
    """Остановить старт, если таблицы LangGraph продублированы в `public`.

    Обёртка над `PersistenceHandle.assert_no_public_langgraph_copies`: сам
    инвариант проверяется при открытии пула (`init_persistence_with_fallback`)
    до bind/MCP/provisioning; функция оставлена для тестов и явных вызовов.
    """
    await handle.assert_no_public_langgraph_copies()


def resolve_execution_mode(requested: str, backend: str) -> tuple[str, str | None]:
    """Вывести эффективный режим исполнения из запроса и backend.

    Memory-контейнер существует только для тестов: запусков он не исполняет,
    поэтому всегда `inprocess`. PostgreSQL без worker-режима — деградация
    `mode_inprocess`; только `worker` включает очередь и run-worker.
    """
    if backend not in {'memory', 'postgres'}:
        raise ValueError(f'неизвестный backend: {backend}')
    if backend == 'memory':
        return 'inprocess', 'test_storage'
    if requested == 'worker':
        return 'worker', None
    _log.error(
        'чат отключён: режим inprocess не исполняет запуски, требуются PostgreSQL и worker',
        extra={'reason': 'mode_inprocess', 'requested': requested, 'effective': 'inprocess'},
    )
    return 'inprocess', 'mode_inprocess'


def _env_flag(name: str) -> bool:
    """Прочитать булев env-флаг (`1/true/yes/on`)."""
    return os.getenv(name, '').strip().lower() in TRUTHY_VALUES


def _bootstrap_admin_forbidden(role: str) -> bool:
    """Запрещена ли bootstrap-роль `admin` в текущем профиле.

    В production env-провижининг исполняется анонимным `/readyz` и не имеет
    отзыва, поэтому постоянный администратор с паролем из env допустим только
    при явном `SISYPHUS_BOOTSTRAP_ALLOW_ADMIN=1`.
    """
    if role != 'admin' or detect_profile() != Environment.PROD:
        return False
    return not _env_flag('SISYPHUS_BOOTSTRAP_ALLOW_ADMIN')


async def ensure_bootstrap_user(container: AppContainer, handle: PersistenceHandle) -> None:
    """Создать bootstrap-пользователя из env, если он ещё не существует.

    Это provisioning для локального/multi-user контура, не публичная
    регистрация. Пароль читается из env и в логи не попадает; создание и
    наличие пользователя пишутся в INFO с `user_id`/`role`.

    В `APP_ENV=prod` роль `admin` без `SISYPHUS_BOOTSTRAP_ALLOW_ADMIN` не
    создаётся: production-пользователей провижинит CLI `create_user`, а
    release-preflight требует отсутствия bootstrap-кредов в env.
    """
    username = os.getenv('SISYPHUS_BOOTSTRAP_USERNAME', '').strip().lower()
    password = os.getenv('SISYPHUS_BOOTSTRAP_PASSWORD', '')
    if not username or not password:
        return
    user_id = os.getenv('SISYPHUS_BOOTSTRAP_USER_ID', 'usr_admin').strip() or 'usr_admin'
    role = os.getenv('SISYPHUS_BOOTSTRAP_ROLE', 'admin').strip() or 'admin'
    if _bootstrap_admin_forbidden(role):
        _log.error(
            'bootstrap-администратор запрещён в production',
            extra={'user_id': user_id, 'role': role, 'reason': 'bootstrap_admin_forbidden'},
        )
        return
    existing: User | None = None
    created = False
    try:
        if handle.is_postgres and handle.postgres_runtime is not None:
            users = PostgresUserRepository(pool=handle.postgres_runtime.pool)
            existing = await users.get_by_username(username)
            if existing is None:
                await users.register_user(user_id=user_id, username=username, password=password, role=role)
                created = True
        else:
            existing = await container.user_repo.get_by_username(username)
            if existing is None:
                container.user_repo.register_user(user_id=user_id, username=username, password=password, role=role)
                created = True
    except Exception as exc:  # noqa: BLE001 - bootstrap не должен ронять старт UI
        _log.warning(
            'не удалось создать bootstrap-пользователя',
            extra={'error_type': type(exc).__name__},
        )
        return
    if created:
        _log.info('bootstrap-пользователь создан', extra={'user_id': user_id, 'role': role})
    else:
        _log.info(
            'bootstrap-пользователь уже существует',
            extra={
                'user_id': existing.id if existing is not None else user_id,
                'role': existing.role if existing is not None else role,
            },
        )


async def provision_user(
    container: AppContainer,
    handle: PersistenceHandle,
    *,
    user_id: str,
    username: str,
    password: str,
    role: str,
) -> User:
    """Создать provisioning-пользователя или вернуть существующего по логину.

    Пароль хранится только как хеш. Повтор с тем же логином не перезаписывает
    запись: репозиторий возвращает существующего пользователя, поэтому CLI
    идемпотентен по `username`.

    Args:
        container: Собранный composition root (источник in-memory репозитория).
        handle: Активный handle персистентности после `ensure_runtime_ready`.
        user_id: Стабильный идентификатор для новой записи.
        username: Логин; нормализуется репозиторием в lower-case.
        password: Пароль в открытом виде для хеширования; не логируется.
        role: Роль доступа (`user`/`admin`), проверяется доменом.
    """
    if handle.is_postgres and handle.postgres_runtime is not None:
        users = PostgresUserRepository(pool=handle.postgres_runtime.pool)
        return await users.register_user(
            user_id=user_id,
            username=username,
            password=password,
            role=role,
        )
    existing = await container.user_repo.get_by_username(username)
    if existing is not None:
        return cast('User', existing)
    return cast(
        'User',
        container.user_repo.register_user(
            user_id=user_id,
            username=username,
            password=password,
            role=role,
        ),
    )


async def reconcile_runs(container: AppContainer) -> None:
    """Восстановить прерванные запуски после смены хранилища.

    Вызывается при инициализации рантайма, то есть **после** привязки PostgreSQL:
    до этого `run_coordinator` работает с in-memory адаптером, и восстанавливать нечего.
    Сбой восстановления не должен блокировать старт чата.
    """
    try:
        restored = await container.run_coordinator.reconcile_stale()
    except Exception as exc:  # noqa: BLE001 - диагностика запусков не должна ломать сценарий
        _log.warning('не удалось восстановить прерванные запуски', extra={'error_type': type(exc).__name__})
        return
    if restored:
        # Периодический reconcile worker-а логирует то же событие на INFO;
        # здесь достаточно DEBUG, чтобы не дублировать его на старте.
        _log.debug('прерванные запуски восстановлены', extra={'count': restored})


async def expire_stale_proposals(container: AppContainer) -> None:
    """Погасить proposals терминальных/просроченных запусков при старте.

    Сбой политики не должен блокировать чат: worker повторит её периодически.
    """
    try:
        expired = await container.expire_stale_proposals_use_case.execute()
    except Exception as exc:  # noqa: BLE001 - диагностика не должна ломать сценарий
        _log.warning('не удалось погасить устаревшие proposals', extra={'error_type': type(exc).__name__})
        return
    if expired:
        _log.info('устаревшие proposals погашены', extra={'count': expired})


async def expire_memory(container: AppContainer) -> None:
    """Применить retention памяти (candidate/episodic) при старте."""
    try:
        expired = await container.memory_service.expire_stale()
    except Exception as exc:  # noqa: BLE001 - retention не должен блокировать чат
        _log.warning('retention памяти не выполнен', extra={'error_type': type(exc).__name__})
        return
    if expired:
        _log.info('истёкшие записи памяти помечены expired', extra={'count': expired})


async def process_memory_jobs(container: AppContainer) -> None:
    """Дочитать pending jobs памяти после рестарта (идемпотентно)."""
    try:
        processed = await container.memory_job_service.process_pending(limit=50)
    except Exception as exc:  # noqa: BLE001 - jobs не должны блокировать старт
        _log.warning('memory jobs не обработаны при старте', extra={'error_type': type(exc).__name__})
        return
    if processed:
        _log.info('memory jobs обработаны при старте', extra={'count': processed})


__all__ = [
    'assert_no_public_langgraph_copies',
    'ensure_bootstrap_user',
    'expire_memory',
    'expire_stale_proposals',
    'process_memory_jobs',
    'provision_user',
    'reconcile_runs',
    'resolve_execution_mode',
]
