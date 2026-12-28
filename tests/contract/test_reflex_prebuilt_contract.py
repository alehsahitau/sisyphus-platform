"""Контракт prebuilt-запуска с внутренними именами установленного Reflex 0.12.1."""

from __future__ import annotations

import importlib

from reflex_base import constants
from reflex_base.environment import environment

from src.ui_reflex.run import LOOP_FACTORY
from src.ui_reflex.runtime.loop import selector_loop_factory


def test_internal_env_names_match_installed_reflex() -> None:
    """Prebuilt-режим использует реальные внутренние имена env Reflex, а не догадки."""
    assert environment.REFLEX_COMPILE_CONTEXT.name == '__REFLEX_COMPILE_CONTEXT'
    assert environment.REFLEX_SKIP_COMPILE.name == '__REFLEX_SKIP_COMPILE'
    assert environment.REFLEX_MOUNT_FRONTEND_COMPILED_APP.name == '__REFLEX_MOUNT_FRONTEND_COMPILED_APP'
    assert environment.REFLEX_ENV_MODE.name == 'REFLEX_ENV_MODE'
    assert environment.REFLEX_FRONTEND_PORT.name == 'REFLEX_FRONTEND_PORT'
    assert environment.REFLEX_BACKEND_PORT.name == 'REFLEX_BACKEND_PORT'
    assert environment.REFLEX_USE_GRANIAN.name == 'REFLEX_USE_GRANIAN'
    assert constants.CompileContext.RUN.value == 'run'
    assert constants.Env.PROD.value == 'prod'


def test_prebuilt_entrypoints_exist_in_installed_reflex() -> None:
    """Сборка и сервер опираются на существующие точки входа установленной версии."""
    reflex_cli = importlib.import_module('reflex.reflex')
    build = importlib.import_module('reflex.utils.build')
    exec_module = importlib.import_module('reflex.utils.exec')

    assert callable(getattr(reflex_cli, '_compile_app', None))
    assert callable(getattr(build, 'setup_frontend_prod', None))
    assert callable(getattr(exec_module, '_backend_app', None))

    module_path, _, attribute = LOOP_FACTORY.partition(':')
    loop_module = importlib.import_module(module_path)
    assert callable(getattr(loop_module, attribute, None))


def test_uvicorn_accepts_dotted_selector_loop_factory() -> None:
    """Uvicorn 0.58 трактует строку `module:function` loop как фабрику цикла."""
    from uvicorn.config import Config  # noqa: PLC0415 - проверяется установленная версия uvicorn

    config = Config(app='reflex.utils.exec:_backend_app', factory=True, loop=LOOP_FACTORY)

    assert config.get_loop_factory() is selector_loop_factory
