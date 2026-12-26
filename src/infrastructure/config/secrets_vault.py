"""Настройки Secret Vault (префикс `SECRETS_VAULT_`).

TOML-файла нет намеренно (`config_files = ()`): ключи KEK и активная версия —
граница запуска и секреты, они приходят из окружения или secret mount, а не из
поставки. Поле `active_kek_version` задаёт версию по умолчанию
(`SECRETS_VAULT_ACTIVE_KEK_VERSION`), но переменная `SISYPHUS_SECRETS_KEK_ACTIVE`
сильнее него. Сами ключи лежат в `SISYPHUS_SECRETS_KEK_V<N>` (base64 32 байта
или 64 hex-символа).

Политика `prod`: при `require_kek_in_prod=True` граница запуска/preflight
обязана вызвать `validate_active_kek()` и не стартовать без валидного KEK;
подключение этого вызова к bootstrap — отдельный слой интеграции.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, Literal

from pydantic import Field

from src.infrastructure.config.app_config import BaseAppConfig
from src.infrastructure.security.secrets_vault import EnvKekProvider

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ['SecretsVaultConfig']

#: Поддерживаемый провайдер KEK; KMS подключается через интерфейс `KekProvider`.
KekProviderName = Literal['env']


class SecretsVaultConfig(BaseAppConfig):
    """Параметры Secret Vault (`SECRETS_VAULT_*` и дефолты класса).

    Attributes:
        provider: Провайдер KEK; в этом срезе `env`.
        active_kek_version: Версия KEK по умолчанию (положительная).
        require_kek_in_prod: Требовать валидный KEK в `prod` (fail-closed).
    """

    model_config = BaseAppConfig.build_config(env_prefix='SECRETS_VAULT_')
    config_files: ClassVar[tuple[str, ...]] = ()

    provider: KekProviderName = 'env'
    active_kek_version: int = Field(default=1, ge=1)
    require_kek_in_prod: bool = True

    def check_invariants(self) -> None:
        """Проверить закрытый набор провайдера KEK.

        Валидация ключа выполняется `validate_active_kek()` на границе запуска:
        конфиг может загружаться и для операций без обращения к KEK, а
        fail-closed в `prod` подключается к bootstrap вместе с Secret Vault.
        """
        if self.provider != 'env':
            raise ValueError('provider Secret Vault: допустимо только env.')

    def validate_active_kek(self, *, env: Mapping[str, str] | None = None) -> int:
        """Проверить активный KEK по профилю и вернуть его версию.

        Args:
            env: Снимок окружения (тесты/preflight); по умолчанию `os.environ`.

        Returns:
            Активная версия KEK.

        Raises:
            SecretVaultKeyError: Ключ активной версии отсутствует или неверен.
        """
        provider = EnvKekProvider(active_version=self.active_kek_version, env=env)
        return provider.validate_active_kek()
