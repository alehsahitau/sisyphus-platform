"""Decision models слой: типизированная оценка состояния за фича-флагом.

Слой отвечает за два потребителя: маршрутизацию модели (`ModelRouterMiddleware`)
и allowlist рискованных вызовов инструментов (`AutoModeMiddleware`). Оба
используют один backend-классификатор (`typesafe`, `openai`, `google`) и
проверяются рантайм-политикой с kill switch и бюджетом вызовов на запуск.

Файла `config/decision_models.toml` нет намеренно: все значения — дефолты
класса, а файл из одних дефолтов замораживает их. Стенд задаёт параметры через
env (`DECISION_MODELS_*`).
"""

from __future__ import annotations

import ipaddress
import logging
from typing import ClassVar, Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr

from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

#: Модель TypeSafe по умолчанию: совпадает с дефолтом SDK.
DEFAULT_TYPESAFE_MODEL = 'jev-latest'

#: Хосты, для которых локальный endpoint допустим без TLS.
_LOOPBACK_HOSTS: frozenset[str] = frozenset({'127.0.0.1', 'localhost', '::1'})

_log = logging.getLogger(__name__)


class DecisionRouteSection(ConfigSection):
    """Описание одного маршрута `ModelRouterMiddleware`.

    `provider` — имя профиля `LLMConfig`, из которого composition root строит
    модель; `model` — дополнительное имя модели для выбора профиля или явного
    создания. `criteria` уходит в `Choice` как описание подходящих задач;
    пустое значение заменяется идентификатором маршрута.
    """

    provider: str = ''
    model: str = ''
    criteria: str = ''


class DecisionModelsConfig(BaseAppConfig):
    """Включение и параметры слоя decision models."""

    model_config = BaseAppConfig.build_config(env_prefix='DECISION_MODELS_')
    config_files: ClassVar[tuple[str, ...]] = ()

    enabled: bool = False
    backend: Literal['typesafe', 'openai', 'google'] = 'typesafe'
    model: str = ''
    base_url: str = ''
    api_key: SecretStr = SecretStr('')
    timeout_ms: int = Field(default=3000, gt=0, le=60000)
    max_calls_per_run: int = Field(default=20, ge=1, le=1000)
    router_enabled: bool = False
    auto_mode_enabled: bool = False
    routes: dict[str, DecisionRouteSection] = Field(default_factory=dict)

    @property
    def effective_model(self) -> str:
        """Вернуть модель backend с дефолтом TypeSafe."""
        model = self.model.strip()
        if model:
            return model
        if self.backend == 'typesafe':
            return DEFAULT_TYPESAFE_MODEL
        return ''

    @property
    def api_key_value(self) -> str:
        """Вернуть значение ключа без обёртки `SecretStr` для передачи в SDK."""
        return self.api_key.get_secret_value().strip()

    @property
    def has_loopback_base_url(self) -> bool:
        """Признак локального loopback-endpoint (разрешён без TLS и ключа)."""
        if not self.base_url.strip():
            return False
        parsed = urlparse(self.base_url.strip())
        return _is_loopback_host((parsed.hostname or '').lower())

    def check_invariants(self) -> None:
        """Проверить условия, при которых слой может работать.

        Raises:
            ValueError: Подфлаг без мастер-флага, роутер без маршрутов,
                небезопасная схема адреса, отсутствие модели или ключа у
                внешнего backend.
        """
        if self.router_enabled and not self.enabled:
            raise ValueError('router_enabled требует enabled=true')
        if self.auto_mode_enabled and not self.enabled:
            raise ValueError('auto_mode_enabled требует enabled=true')
        self._check_routes()
        if self.base_url.strip():
            self._check_base_url()
        if self.backend == 'typesafe':
            if (self.enabled or self.base_url.strip()) and not self.has_loopback_base_url and not self.api_key_value:
                raise ValueError('backend=typesafe требует api_key вне loopback-endpoint')
            return
        if not self.model.strip():
            raise ValueError(f'backend={self.backend} требует model')
        if not self.api_key_value:
            raise ValueError(f'backend={self.backend} требует api_key')

    def _check_routes(self) -> None:
        """Проверить секции маршрутов, когда включён роутер."""
        if not self.router_enabled:
            return
        if not self.routes:
            raise ValueError('router_enabled требует непустые routes')
        for route_id, route in self.routes.items():
            if not route_id.strip():
                raise ValueError('routes содержит пустой идентификатор маршрута')
            if not (route.provider.strip() or route.model.strip()):
                raise ValueError(f'маршрут {route_id!r} требует provider или model')

    def _check_base_url(self) -> None:
        """Проверить схему адреса: HTTP допустим только для loopback-хоста."""
        raw = self.base_url.strip()
        parsed = urlparse(raw)
        host = (parsed.hostname or '').lower()
        if parsed.scheme not in {'http', 'https'} or not host:
            raise ValueError('base_url должен быть http(s)-адресом с хостом')
        if parsed.scheme == 'http' and not _is_loopback_host(host):
            raise ValueError('base_url с http допустим только для loopback-хоста')


def _is_loopback_host(host: str) -> bool:
    """Определить, указывает ли хост на loopback-интерфейс."""
    if not host:
        return False
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        _log.debug('хост не является IP-адресом', extra={'code': 'decision_model_host_not_ip'})
        return False


__all__ = ['DEFAULT_TYPESAFE_MODEL', 'DecisionModelsConfig', 'DecisionRouteSection']
