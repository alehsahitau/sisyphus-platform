"""Runtime-переменные Sisyphus (`SISYPHUS_*`), которые читают code-пути.

Все значения — граница запуска, а не поведение подсистемы, поэтому файла
`config/runtime_env.toml` нет: источник — окружение процесса и dotenv-файлы
стенда. Типизированные поля дают единый разбор булевых флагов и `enc:`-секретов,
а константы дефолтов не дублируются в `bootstrap`/`preflight`.

Имена переменных совпадают с прежними (`SISYPHUS_BOOTSTRAP_USERNAME`,
`SISYPHUS_SESSION_COOKIE_SECURE`, `SISYPHUS_API_TOKEN_RECHECK_SECONDS`,
`SISYPHUS_PDF_FONT_PATH`, `SISYPHUS_VERSION`), поэтому существующие стенды
продолжают работать без правки окружения.
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field, SecretStr

from src.application.identity.auth import SESSION_RECHECK_SECONDS
from src.infrastructure.config.app_config import BaseAppConfig

__all__ = [
    'DEFAULT_API_TOKEN_RECHECK_SECONDS',
    'DEFAULT_BOOTSTRAP_ROLE',
    'DEFAULT_BOOTSTRAP_USER_ID',
    'DEFAULT_SERVICE_VERSION',
    'RuntimeEnvConfig',
]

#: Окно перепроверки CLI-токена по умолчанию совпадает с окном сессии.
DEFAULT_API_TOKEN_RECHECK_SECONDS: float = SESSION_RECHECK_SECONDS

#: Дефолты bootstrap-пользователя: одни для provisioning и preflight.
DEFAULT_BOOTSTRAP_USER_ID: str = 'usr_admin'
DEFAULT_BOOTSTRAP_ROLE: str = 'admin'

#: Версия сборки по умолчанию для `service.version` спанов и логов.
DEFAULT_SERVICE_VERSION: str = 'dev'


class RuntimeEnvConfig(BaseAppConfig):
    """Типизированные runtime-переменные границы запуска (`SISYPHUS_*`).

    Attributes:
        bootstrap_username: Логин bootstrap-пользователя (пусто — не создавать).
        bootstrap_password: Пароль bootstrap-пользователя; секрет расшифровывается.
        bootstrap_user_id: Идентификатор нового bootstrap-пользователя.
        bootstrap_role: Роль нового bootstrap-пользователя.
        bootstrap_allow_admin: Разрешать bootstrap-роль `admin` в production.
        session_cookie_secure: Флаг `Secure`/`__Host-` для cookie сессии.
        api_token_recheck_seconds: Окно кэширования проверки CLI-токена.
        pdf_font_path: Путь к TTF-шрифту с кириллицей для PDF-fallback.
        version: Версия сборки (`service.version` спанов и поле `env` логов).
    """

    model_config = BaseAppConfig.build_config(env_prefix='SISYPHUS_')
    config_files: ClassVar[tuple[str, ...]] = ()

    bootstrap_username: str = ''
    bootstrap_password: SecretStr = SecretStr('')
    bootstrap_user_id: str = DEFAULT_BOOTSTRAP_USER_ID
    bootstrap_role: str = DEFAULT_BOOTSTRAP_ROLE
    bootstrap_allow_admin: bool = False
    session_cookie_secure: bool = True
    api_token_recheck_seconds: float = Field(default=DEFAULT_API_TOKEN_RECHECK_SECONDS, ge=0)
    pdf_font_path: str = ''
    version: str = DEFAULT_SERVICE_VERSION

    def check_invariants(self) -> None:
        """Кросс-полевых правил нет: типы и границы проверены pydantic."""
