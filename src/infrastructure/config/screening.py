"""Screening-слой: вероятностный pre-filter вызовов инструментов (`SCREENING_`).

Screening — System-1 оценка «нужен ли этот вызов инструмента вообще» дешёвой
моделью до дорогого пути. Он не заменяет ACL, HITL и retry: отрицательное
решение лишь снимает вызов раньше проверок, а положительное никогда не выдаёт
approval и не расширяет полномочия инструмента.

Tri-state из `FeatureConfig` здесь не используется: там состояние видимых
действий интерфейса (`off`/`soon`/`on`), а это серверный режим исполнения,
который выключен по умолчанию и включается осознанно на стенде.

Файла `config/screening.toml` нет намеренно: все значения — дефолты класса, а
файл из одних дефолтов «замораживает» их и валит проверку каталога конфигов.
Стенд задаёт значения через env (`SCREENING_*`).
"""

from __future__ import annotations

from typing import ClassVar, Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr

from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

#: Хосты, для которых typesafe-endpoint допустим без TLS (локальный стенд).
_LOOPBACK_HOSTS: frozenset[str] = frozenset({'127.0.0.1', 'localhost', '::1'})


class ScreeningTaskSection(ConfigSection):
    """Настройки одного проверяемого инструмента.

    `calibration_id` называет калибровку, на которой посчитан порог: без него
    значение нельзя сопоставить с новой выборкой и отличить «не откалибровано»
    от «откалибровано давно».
    """

    enabled: bool = False
    accept_threshold: float = Field(default=0.8, ge=0.5, le=1.0)
    calibration_id: str = 'uncalibrated'


class ScreeningConfig(BaseAppConfig):
    """Включение и параметры screening-слоя.

    Режимы: `shadow` только считает решения и пишет их в наблюдаемость, `enforce`
    снял бы вызовы по решению модели. В v1 доступен только `shadow`:
    `enforce` без калибровки на реальном трафике и без typesafe-endpoint
    превратил бы вероятностную оценку в ограничение функциональности.
    """

    model_config = BaseAppConfig.build_config(env_prefix='SCREENING_')
    config_files: ClassVar[tuple[str, ...]] = ('config/screening.toml',)

    enabled: bool = False
    mode: Literal['shadow', 'enforce'] = 'shadow'
    backend: Literal['fake', 'typesafe'] = 'fake'
    base_url: str = ''
    api_key: SecretStr = SecretStr('')
    timeout_ms: int = Field(default=150, gt=0, le=2000)
    max_calls_per_run: int = Field(default=20, ge=1, le=1000)
    sample_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    #: `structural` передаёт только имена и схему вызова, `text` — ещё и текст
    #: аргументов; второй режим допустим только на собственном endpoint.
    content_mode: Literal['structural', 'text'] = 'structural'
    max_context_chars: int = Field(default=4000, gt=0)
    max_questions: int = Field(default=8, gt=0, le=64)
    policy_version: str = 'screening.v1'
    tasks: dict[str, ScreeningTaskSection] = Field(default_factory=dict)

    def check_invariants(self) -> None:
        """Проверить условия, при которых слой вообще может работать.

        Raises:
            ValueError: `enforce` в v1, включённая задача без мастер-флага,
                `text` без typesafe-backend, непустой typesafe-endpoint без
                допустимой схемы.
        """
        if self.mode == 'enforce':
            raise ValueError('enforce не поддержан: сначала shadow и калибровка')
        enabled_tasks = sorted(name for name, task in self.tasks.items() if task.enabled)
        if enabled_tasks and not self.enabled:
            raise ValueError(f'задачи {enabled_tasks} требуют enabled=true')
        if self.content_mode == 'text' and self.backend != 'typesafe':
            raise ValueError('content_mode=text требует backend=typesafe')
        if self.backend == 'typesafe':
            self._check_typesafe_endpoint()

    def _check_typesafe_endpoint(self) -> None:
        """Проверить endpoint typesafe-бэкенда; для `fake` проверка не выполняется.

        Raises:
            ValueError: Адрес пуст или схема не `https` вне loopback-хоста.
        """
        if not self.base_url.strip():
            raise ValueError('backend=typesafe требует base_url')
        parsed = urlparse(self.base_url)
        host = (parsed.hostname or '').lower()
        if parsed.scheme != 'https' and host not in _LOOPBACK_HOSTS:
            raise ValueError('backend=typesafe требует https вне loopback-хоста')


__all__ = ['ScreeningConfig', 'ScreeningTaskSection']
