"""Decision models слой: типизированная оценка состояния за фича-флагом.

Слой отвечает за потребителей decision models: маршрутизацию модели
(`ModelRouterMiddleware`), allowlist вызовов инструментов
(`AutoModeMiddleware`) и независимые подфлаги `steer_triage_enabled`,
`gearshift_enabled`, `autonomy_enabled`, `fork_advisor_enabled`,
`speculative_fork_enabled`, `skill_automode_enabled`, пороги `fork_advisor_min_confidence`
и `speculative_fork_adjudication_min_confidence`. Все они используют один
backend-классификатор (`typesafe`, `openai`, `google`) и проверяются
рантайм-политикой с kill switch и бюджетом вызовов на запуск. При
`enabled=false` слой не делает ни одного вызова классификатора, а включённый
подфлаг без мастер-флага отклоняется инвариантом.

Файла `config/decision_models.toml` нет намеренно: все значения — дефолты
класса, а файл из одних дефолтов замораживает их. Стенд задаёт параметры через
env (`DECISION_MODELS_*`).
"""

from __future__ import annotations

import ipaddress
import logging
import math
from typing import Any, ClassVar, Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator

from src.application.llm.capabilities import ALLOWED_REASONING_EFFORTS
from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

#: Модель TypeSafe по умолчанию: совпадает с дефолтом SDK.
DEFAULT_TYPESAFE_MODEL = 'jev-latest'

#: Синтетический идентификатор app-соединения для legacy-полей decision models.
LEGACY_PROVIDER_ALIAS = 'decision_models'

#: Допустимые драйверы собственного классификатора decision models.
DECISION_DRIVERS: frozenset[str] = frozenset({'typesafe', 'openai', 'google'})

#: Верхняя граница порогов/оценки сложности передач.
_GEARSHIFT_SCORE_MAX = 2.0

#: Хосты, для которых локальный endpoint допустим без TLS.
_LOOPBACK_HOSTS: frozenset[str] = frozenset({'127.0.0.1', 'localhost', '::1'})

#: Подфлаги потребителей: каждый требует мастер-флага `enabled`.
_SUBFLAGS: tuple[str, ...] = (
    'router_enabled',
    'auto_mode_enabled',
    'steer_triage_enabled',
    'gearshift_enabled',
    'autonomy_enabled',
    'fork_advisor_enabled',
    'speculative_fork_enabled',
    'skill_automode_enabled',
)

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
    #: Адресация app-соединения из runtime-каталога (новый путь).
    provider: str = ''
    #: Драйвер классификатора; пусто — берётся `backend` (совместимость).
    driver: Literal['', 'typesafe', 'openai', 'google'] = ''
    #: Явное подтверждение, что OpenAI-совместимый endpoint работает без ключа.
    no_auth: bool = False
    model: str = ''
    base_url: str = ''
    api_key: SecretStr = SecretStr('')
    timeout_ms: int = Field(default=3000, gt=0, le=60000)
    max_calls_per_run: int = Field(default=20, ge=1, le=1000)
    router_enabled: bool = False
    auto_mode_enabled: bool = False
    steer_triage_enabled: bool = False
    gearshift_enabled: bool = False
    autonomy_enabled: bool = False
    autonomy_high_min_confidence: float = Field(default=0.9, ge=0.5, le=1.0)
    autonomy_unattended_min_confidence: float = Field(default=0.75, ge=0.5, le=1.0)
    fork_advisor_enabled: bool = False
    fork_advisor_min_confidence: float = Field(default=0.75, ge=0.5, le=1.0)
    speculative_fork_enabled: bool = False
    speculative_fork_adjudication_min_confidence: float = Field(default=0.7, ge=0.5, le=1.0)
    skill_automode_enabled: bool = False
    skill_automode_max_risk: float = Field(default=0.2, gt=0, le=0.5)
    skill_automode_allow_create: bool = False
    steer_triage_side_branch_min_confidence: float = Field(default=0.8, ge=0.5, le=1.0)
    steer_triage_max_side_branch_per_run: int = Field(default=3, ge=1, le=10)
    gearshift_route_low: str = ''
    gearshift_route_standard: str = ''
    gearshift_route_high: str = ''
    gearshift_effort_low: str = 'low'
    gearshift_effort_standard: str = ''
    gearshift_effort_high: str = 'high'
    gearshift_high_threshold: float = Field(default=1.5, ge=0, le=2)
    gearshift_low_threshold: float = Field(default=0.5, ge=0, le=2)
    gearshift_classify_every_calls: int = Field(default=3, ge=1, le=20)
    gearshift_min_dwell_calls: int = Field(default=2, ge=0, le=20)
    gearshift_max_shifts_per_run: int = Field(default=3, ge=0, le=20)
    gearshift_breaker_repeats: int = Field(default=2, ge=1, le=10)
    routes: dict[str, DecisionRouteSection] = Field(default_factory=dict)

    @property
    def effective_driver(self) -> str:
        """Вернуть выбранный драйвер: `driver` сильнее legacy `backend`."""
        value = str(getattr(self, 'driver', '') or '').strip().lower()
        return value or str(getattr(self, 'backend', '') or '').strip().lower()

    @property
    def effective_model(self) -> str:
        """Вернуть модель backend с дефолтом TypeSafe."""
        model = self.model.strip()
        if model:
            return model
        if self.has_provider_addressing:
            return ''
        if self.effective_driver == 'typesafe':
            return DEFAULT_TYPESAFE_MODEL
        return ''

    @property
    def has_provider_addressing(self) -> bool:
        """Настроена ли адресация app-соединения вместо legacy-полей."""
        return bool(str(getattr(self, 'provider', '') or '').strip())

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

    @field_validator('provider', mode='before')
    @classmethod
    def _normalize_provider(cls, value: Any) -> Any:
        """Нормализовать идентификатор app-провайдера в нижний регистр."""
        return str(value).strip().lower() if value is not None else value

    @field_validator('driver', mode='before')
    @classmethod
    def _normalize_driver(cls, value: Any) -> Any:
        """Нормализовать драйвер; пустое значение совместимо с legacy."""
        if value is None:
            return ''
        return str(value).strip().lower()

    def check_invariants(self) -> None:
        """Проверить условия, при которых слой может работать.

        Raises:
            ValueError: Подфлаг без мастер-флага, `speculative_fork_enabled` без
                `fork_advisor_enabled`, роутер без маршрутов, небезопасная схема
                адреса, отсутствие модели или ключа у внешнего backend.
        """
        for flag in _SUBFLAGS:
            if getattr(self, flag) and not self.enabled:
                raise ValueError(f'{flag} требует enabled=true')
        if self.speculative_fork_enabled and not self.fork_advisor_enabled:
            raise ValueError('speculative_fork_enabled требует fork_advisor_enabled=true')
        if self.skill_automode_allow_create and not self.skill_automode_enabled:
            raise ValueError('skill_automode_allow_create требует skill_automode_enabled=true')
        self._check_routes()
        self._check_gearshift()
        if self.has_provider_addressing:
            self._check_provider_addressing()
            return
        self._check_legacy_endpoint()

    def _check_legacy_endpoint(self) -> None:
        """Проверить legacy-поля backend/base_url/api_key/model."""
        if self.base_url.strip():
            self._check_base_url()
        driver = self.effective_driver
        if driver not in DECISION_DRIVERS:
            raise ValueError(f'неизвестный драйвер decision models: {driver!r}')
        if driver == 'typesafe':
            if (
                (self.enabled or self.base_url.strip())
                and not self.has_loopback_base_url
                and not self.api_key_value
                and not bool(getattr(self, 'no_auth', False))
            ):
                raise ValueError('backend=typesafe требует api_key вне loopback-endpoint')
            return
        if not self.model.strip():
            raise ValueError(f'backend={self.backend} требует model')
        if driver == 'openai' and (
            self.api_key_value or self.has_loopback_base_url or bool(getattr(self, 'no_auth', False))
        ):
            return
        if not self.api_key_value:
            raise ValueError(f'backend={self.backend} требует api_key')

    def _check_provider_addressing(self) -> None:
        """Проверить новый путь адресации app-соединения."""
        if self.base_url.strip() or self.api_key_value:
            raise ValueError('provider не сочетается с base_url/api_key: адрес и ключ берутся из app-соединения')
        driver = self.effective_driver
        if driver not in DECISION_DRIVERS:
            raise ValueError(f'неизвестный драйвер decision models: {driver!r}')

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

    def _check_gearshift(self) -> None:
        """Проверить маршруты, уровни effort и пороги CognitiveGearshift."""
        low = float(self.gearshift_low_threshold)
        high = float(self.gearshift_high_threshold)
        if not (math.isfinite(low) and math.isfinite(high)) or not (0.0 <= low < high <= _GEARSHIFT_SCORE_MAX):
            raise ValueError('gearshift_low_threshold должен быть меньше gearshift_high_threshold в диапазоне 0..2')
        for gear, field in (
            ('low', 'gearshift_route_low'),
            ('standard', 'gearshift_route_standard'),
            ('high', 'gearshift_route_high'),
        ):
            route_id = str(getattr(self, field)).strip()
            if not route_id:
                continue
            route = self.routes.get(route_id)
            if route is None:
                raise ValueError(f'{field} ссылается на неизвестный маршрут {route_id!r}')
            if not (route.provider.strip() or route.model.strip()):
                raise ValueError(f'gearshift-маршрут {route_id!r} для {gear} требует provider или model')
        for field in ('gearshift_effort_low', 'gearshift_effort_standard', 'gearshift_effort_high'):
            raw = str(getattr(self, field)).strip().lower()
            if raw and raw not in ALLOWED_REASONING_EFFORTS:
                allowed = ', '.join(sorted(ALLOWED_REASONING_EFFORTS))
                raise ValueError(f'{field} должен быть пустым или одним из: {allowed}')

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
