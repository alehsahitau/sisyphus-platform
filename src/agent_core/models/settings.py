"""Конфигурация LLM-провайдеров агентного ядра.

Модуль описывает профили моделей (`ProviderProfile` и наследники) и конфиг
`LLMConfig`, построенный на общем фундаменте `BaseAppConfig`. Профили —
это чистые данные: никакой инициализации SDK здесь не происходит, за сборку
`BaseChatModel` отвечает `src.agent_core.models.factory`.

Поддерживаемые виды провайдеров (`ProviderKind`):
    * `ollama` — основной путь: локальный сервинг;
    * `mistralai`, `openai`, `deepseek` — внешние дефолтные API;
    * `openai_compatible` — любые OpenAI-совместимые шлюзы (OpenRouter, vLLM,
      LM Studio, Together, LiteLLM-proxy) через секцию `custom`.

Источники значений и приоритеты наследуются от `BaseAppConfig`
(init kwargs -> env -> dotenv -> `config/llm.toml` -> secrets). Имена
переменных окружения строятся с префиксом `LLM_` и разделителем `__`:

    LLM_DEFAULT_PROVIDER=ollama
    LLM_OLLAMA__MODEL=<локальная модель Ollama>
    LLM_OLLAMA__BASE_URL=http://localhost:11434
    LLM_OLLAMA__NUM_CTX=16384
    LLM_MISTRAL__API_KEY=...
    LLM_MISTRAL__MODEL=mistral-large-latest

Пример вложенной секции важен: env-источник сливается с дефолтами профиля,
поэтому переопределять можно отдельные поля, а не всю секцию целиком.

Секция `custom` задаётся файлом конфигурации (`config/llm.toml`) либо одной
JSON-переменной, поскольку pydantic-settings не умеет собирать словари
моделей из отдельных env-ключей:

    LLM_CUSTOM='{"openrouter": {"model": "openai/gpt-oss-120b", "base_url": "https://openrouter.ai/api/v1"}}'
    OPENROUTER_API_KEY=...   # ключ передаётся через env, не в JSON/TOML

Example:
    ```python
    from src.agent_core.models.settings import LLMConfig

    config = LLMConfig.load()
    profile = config.profile()  # профиль провайдера по умолчанию
    ```
"""

from __future__ import annotations

import os
from enum import StrEnum
from typing import Any, ClassVar

from pydantic import Field, SecretStr, field_validator, model_validator

from src.agent_core.models.errors import UnknownProviderError
from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

#: Имя профиля локального сервинга: это имя поля конфига, а не настройка.
LOCAL_PROVIDER_NAME: str = 'ollama'


#: Имя серверного провайдера по умолчанию: одновременно имя профиля модели и
#: префикс идентификаторов моделей в селекторе (`server:<model>`).
SERVER_PROVIDER_NAME = 'server'


class ProviderKind(StrEnum):
    """Вид провайдера, определяющий способ сборки чат-модели."""

    OLLAMA = 'ollama'
    MISTRALAI = 'mistralai'
    OPENAI = 'openai'
    DEEPSEEK = 'deepseek'
    OPENAI_COMPATIBLE = 'openai_compatible'


def llm_config() -> LLMConfig:
    """Вернуть кэшированный конфиг LLM-слоя.

    Returns:
        Единый на процесс экземпляр `LLMConfig`.
    """
    return LLMConfig.load()


def api_key_env_var(kind: ProviderKind) -> str | None:
    """Вернуть имя переменной окружения с ключом доступа.

    Args:
        kind: Вид провайдера.

    Returns:
        Имя переменной из секции `[api_key_env_vars]` либо `None`.
    """
    return llm_config().api_key_env_vars.get(kind)


def default_base_url(kind: ProviderKind) -> str | None:
    """Вернуть endpoint провайдера по умолчанию.

    Args:
        kind: Вид провайдера.

    Returns:
        Адрес из секции `[base_urls]` либо `None`.
    """
    return llm_config().base_urls.get(kind)


class ModelArgsSection(ConfigSection):
    """Аргументы генерации, которые можно задать для модели в `[models.*]`.

    Attributes:
        temperature: Температура сэмплирования; `None` — не отправлять.
        top_p: Nucleus sampling; `None` — не отправлять.
        top_k: Ограничение кандидатов; поддержано не всеми провайдерами.
        min_p: Минимальная относительная вероятность токена.
        presence_penalty: Штраф за присутствие токена в сгенерированном тексте.
        frequency_penalty: Штраф за частоту токена.
        repetition_penalty: Штраф за повторение; у Ollama называется `repeat_penalty`.
        seed: Seed генерации.
        max_tokens: Лимит ответа; у Ollama отображается в `num_predict`.
        reasoning_effort: Уровень reasoning (`low`/`medium`/`high`/...).
        verbosity: Многословность ответа (OpenAI `text.verbosity`).
        extra_body: Дополнительные поля тела запроса для OpenAI-совместимых шлюзов.
        omit: Канонические аргументы, которые нельзя отправлять даже при явном override.
    """

    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    presence_penalty: float | None = None
    frequency_penalty: float | None = None
    repetition_penalty: float | None = None
    seed: int | None = None
    max_tokens: int | None = None
    reasoning_effort: str | None = None
    verbosity: str | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)
    omit: tuple[str, ...] = ()


class ReasoningCapabilitySection(ConfigSection):
    """Ручное переопределение возможностей модели.

    Заполняется, когда live API провайдера не отдаёт capability-метаданные
    (например, OpenAI `/models`) или когда нужна политика стенда.

    Attributes:
        supported: Поддерживает ли модель reasoning.
        levels: Допустимые уровни (`low`/`medium`/`high`/...).
        default: Уровень по умолчанию, если известен.
        toggle: Можно ли выключить thinking.
        budget: Диапазон thinking-токенов `(min, max)`, если провайдер его задаёт.
        context_window: Максимальное входное окно модели в токенах.
        vision: Поддержка изображений на входе: `True`/`False`/`None` (неизвестно).
        tools: Поддержка вызова инструментов: `True`/`False`/`None` (неизвестно).
    """

    supported: bool | None = None
    levels: tuple[str, ...] = ()
    default: str | None = None
    toggle: bool | None = None
    budget: tuple[int, int] | None = None
    context_window: int | None = Field(default=None, gt=0)
    vision: bool | None = None
    tools: bool | None = None

    @model_validator(mode='after')
    def _validate_capability(self) -> ReasoningCapabilitySection:
        """Проверить согласованность уровней и бюджета.

        Raises:
            ValueError: Если `default` не входит в `levels` или бюджет перевёрнут.
        """
        if self.default is not None and self.levels and self.default not in self.levels:
            raise ValueError(f'default={self.default!r} отсутствует в levels={self.levels!r}')
        if self.budget is not None:
            low, high = self.budget
            if low < 0 or high < low:
                raise ValueError(f'budget={(low, high)!r} должен быть (min >= 0, max >= min)')
        return self


class ProviderProfile(ModelArgsSection):
    """Общие параметры профиля модели, не зависящие от провайдера.

    Attributes:
        model: Идентификатор модели в терминах провайдера; одновременно модель
            профиля по умолчанию.
        label: Отображаемое имя соединения в каталоге; пусто — имя профиля.
        models: Известные модели для селектора; пусто — только `model`.
        user_selectable: Показывать ли соединение в пользовательском выборе модели.
        allowed_models: Явный allowlist моделей; пусто — допустима любая валидная
            модель, известная провайдеру.
        no_auth: Соединение явно работает без ключа (локальный llama.cpp);
            SDK получает только несохраняемый placeholder.
        timeout: Таймаут одного запроса в секундах.
        max_retries: Число повторов на стороне SDK провайдера.
        rate_limit_rps: Ограничение частоты запросов в секунду (`InMemoryRateLimiter`) на профиль;
            `None` — без ограничения со стороны клиента.
        params: Сырые дополнительные kwargs для конструктора чат-модели.
            Точка расширения под провайдер-специфичные поля без правки кода.
    """

    #: Вид провайдера; задаётся конкретным наследником.
    kind: ClassVar[ProviderKind]

    model: str
    label: str = ''
    models: tuple[str, ...] = ()
    user_selectable: bool = True
    allowed_models: tuple[str, ...] = ()
    no_auth: bool = False
    timeout: float = Field(default=120.0, gt=0)
    max_retries: int = Field(default=0, ge=0)
    rate_limit_rps: float | None = Field(default=None, gt=0)
    params: dict[str, Any] = Field(default_factory=dict)

    @property
    def default_model(self) -> str:
        """Вернуть модель профиля по умолчанию."""
        return self.model

    @property
    def provider_kind(self) -> ProviderKind:
        """Вид провайдера текущего профиля.

        Returns:
            Значение `kind`, объявленное классом профиля.
        """
        return type(self).kind

    def without_omitted(self) -> ProviderProfile:
        """Очистить аргументы, исключённые через `omit`.

        `omit` сильнее явных overrides: поле выставляется в `None`, а его
        канонические и SDK-алиасные ключи удаляются из `params`. Сборщики
        моделей трактуют `None` как «не отправлять», поэтому запрещённый
        reasoning-моделью `temperature` не попадёт в запрос.

        Returns:
            Новый профиль с очищенными полями; исходный не мутируется.
        """
        if not self.omit:
            return self
        from src.agent_core.models.args import MANAGED_ARGS, omit_param_keys  # noqa: PLC0415 - разрыв цикла settings ↔ args

        updates: dict[str, Any] = {
            name: None for name in self.omit if name in MANAGED_ARGS and name in type(self).model_fields
        }
        if 'extra_body' in self.omit:
            updates['extra_body'] = {}
        removed = omit_param_keys(self.provider_kind, self.omit)
        if removed:
            updates['params'] = {key: value for key, value in self.params.items() if key not in removed}
        return self.model_copy(update=updates)


class LocalProviderProfile(ProviderProfile):
    """Профиль локального сервинга (Ollama и совместимые по API рантаймы).

    Attributes:
        model: Тег модели Ollama (например, `qwen3:8b`); пустая строка означает,
            что модель не задана, и сборка модели завершится `ProviderConfigError`.
        base_url: Адрес локального сервера Ollama.
        num_ctx: Размер контекстного окна.
        num_predict: Максимум генерируемых токенов; при `None` берётся `max_tokens`.
        keep_alive: Время удержания модели в памяти после запроса.
        reasoning: Режим reasoning: `True`/`False` либо уровень (`'low'`/`'high'`).
        validate_model_on_init: Проверять наличие модели на сервере при создании
            клиента. Делает синхронный сетевой вызов, поэтому по умолчанию
            выключено — для проверки доступности есть асинхронный health-check.
    """

    kind: ClassVar[ProviderKind] = ProviderKind.OLLAMA

    model: str = ''
    base_url: str = 'http://localhost:11434'
    num_ctx: int | None = 8192
    num_predict: int | None = None
    keep_alive: str | int | None = '10m'
    reasoning: bool | str | None = None
    validate_model_on_init: bool = False

    @field_validator('reasoning', mode='before')
    @classmethod
    def _normalize_reasoning(cls, value: Any) -> Any:
        """Преобразовать env-строки `true`/`false` в bool (иначе Ollama получит `"false"`)."""
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {'true', '1', 'yes', 'on'}:
                return True
            if normalized in {'false', '0', 'no', 'off'}:
                return False
        return value


class ApiProviderProfile(ProviderProfile):
    """Профиль внешнего API-провайдера.

    Attributes:
        api_key: Ключ доступа. При `None` ключ ищется по явной ссылке
            `credential_ref`, затем в переменной окружения, принятой для
            соответствующего провайдера.
        credential_ref: Имя переменной окружения с ключом для этого профиля;
            позволяет нескольким custom-endpoint'ам иметь разные ключи. Это
            ссылка, а не значение секрета.
        base_url: Переопределение endpoint (прокси, регион, self-hosted шлюз).
    """

    api_key: SecretStr | None = None
    credential_ref: str = ''
    base_url: str | None = None


class MistralProfile(ApiProviderProfile):
    """Профиль Mistral AI (внешнее API)."""

    kind: ClassVar[ProviderKind] = ProviderKind.MISTRALAI

    model: str = 'mistral-large-latest'


class OpenAIProfile(ApiProviderProfile):
    """Профиль OpenAI (внешнее API)."""

    kind: ClassVar[ProviderKind] = ProviderKind.OPENAI

    model: str = 'gpt-4.1-mini'


class DeepSeekProfile(ApiProviderProfile):
    """Профиль DeepSeek (внешнее API)."""

    kind: ClassVar[ProviderKind] = ProviderKind.DEEPSEEK

    model: str = 'deepseek-chat'


class CustomProviderProfile(ApiProviderProfile):
    """Профиль произвольного OpenAI-совместимого провайдера.

    Подходит для OpenRouter, vLLM, LM Studio, Together, LiteLLM-proxy и любых
    других шлюзов, реализующих `/v1/chat/completions` в контракте OpenAI.

    Attributes:
        base_url: Обязательный адрес шлюза, включая суффикс версии (`/v1`).
        default_headers: Дополнительные заголовки каждого запроса
            (например, `HTTP-Referer` и `X-Title` для OpenRouter).
    """

    kind: ClassVar[ProviderKind] = ProviderKind.OPENAI_COMPATIBLE

    base_url: str
    default_headers: dict[str, str] = Field(default_factory=dict)


class ServerProviderSection(ConfigSection):
    """Серверный OpenAI-совместимый провайдер по умолчанию.

    Задаётся стендом, а не пользователем: каталог `GET {base_url}/models`
    наполняет выбор модели в UI, а чат запускается на выбранной модели. Ключ
    приходит только из окружения.

    Attributes:
        enabled: Зарегистрирован ли провайдер в каталоге моделей.
        label: Подпись провайдера в селекторе модели.
        base_url: Адрес шлюза вместе с суффиксом версии (`/v1`).
        model: Модель по умолчанию: пока каталог не загружен, селектор
            предлагает её.
        api_key: Ключ доступа; в TOML не задаётся, приходит из env.
        headers: Дополнительные заголовки каждого запроса: шлюзы вроде OpenCode Go
            требуют идентификатор сессии, без него запрос отклоняется.
        user_agent: `User-Agent` клиента; шлюзы просят не выдавать себя за SDK.
        timeout: Таймаут одного запроса к модели.
        models_timeout_sec: Таймаут запроса каталога `/models`.
        models_ttl_sec: Сколько секунд кэшировать каталог моделей.
        no_auth: Серверный endpoint явно работает без ключа (локальный шлюз).
    """

    enabled: bool = False
    label: str = 'Server provider'
    base_url: str = ''
    model: str = ''
    api_key: SecretStr | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    user_agent: str = 'sisyphus'
    timeout: float = Field(default=60.0, gt=0)
    models_timeout_sec: float = Field(default=5.0, gt=0)
    models_ttl_sec: float = Field(default=300.0, gt=0)
    no_auth: bool = False

    @property
    def api_key_value(self) -> str:
        """Вернуть ключ доступа (пустая строка, если не задан)."""
        return self.api_key.get_secret_value().strip() if self.api_key is not None else ''

    @property
    def request_headers(self) -> dict[str, str]:
        """Заголовки каждого запроса: явные плюс `User-Agent`, если не задан."""
        headers = dict(self.headers)
        if self.user_agent.strip():
            headers.setdefault('User-Agent', self.user_agent.strip())
        return headers


class UserProvidersSection(ConfigSection):
    """Пользовательские LLM-провайдеры (endpoint + ключ в сессии).

    Attributes:
        enabled: Разрешено ли добавлять своих провайдеров.
        max_per_user: Лимит провайдеров на пользователя.
    """

    enabled: bool = True
    max_per_user: int = Field(default=10, ge=1, le=50)


class ModelPricingSection(ConfigSection):
    """Тариф модели для расчёта стоимости запуска.

    Attributes:
        input_per_1m: Цена входных токенов за 1M (USD).
        output_per_1m: Цена выходных токенов за 1M (USD).
    """

    input_per_1m: float = Field(default=0.0, ge=0)
    output_per_1m: float = Field(default=0.0, ge=0)


def split_model_key(key: str) -> tuple[str, str]:
    """Разделить ключ `provider:model`, сохранив регистр модели.

    Провайдер нормализуется в нижний регистр, идентификатор модели — нет:
    `Qwen/Qwen3-8B` и `qwen/qwen3-8b` могут быть разными моделями.

    Args:
        key: Ключ вида `provider:model`; разделитель — первый `:`.

    Returns:
        Кортеж `(provider, model)`.

    Raises:
        ValueError: Если ключ пуст, не содержит `:` или часть пуста.
    """
    raw = key.strip()
    provider, separator, model = raw.partition(':')
    provider = provider.strip().lower()
    model = model.strip()
    if not separator or not provider or not model:
        raise ValueError(f'Ключ модели должен иметь вид provider:model: {key!r}')
    return provider, model


def normalize_prefixed_keys(value: Any, *, field: str) -> Any:
    """Нормализовать словарь с ключами `provider:model`.

    Args:
        value: Сырое значение секции.
        field: Имя секции для сообщения об ошибке.

    Returns:
        Словарь с нормализованными ключами либо исходное значение.

    Raises:
        ValueError: Если ключ неверен или дублируется после нормализации.
    """
    if not isinstance(value, dict):
        return value
    normalized: dict[str, Any] = {}
    for key, item in value.items():
        provider, model = split_model_key(str(key))
        normalized_key = f'{provider}:{model}'
        if normalized_key in normalized:
            raise ValueError(f'Дублирующийся ключ {field} после нормализации: {normalized_key!r}')
        normalized[normalized_key] = item
    return normalized


class LLMConfig(BaseAppConfig):
    """Конфиг LLM-слоя: набор профилей и провайдер по умолчанию.

    Attributes:
        default_provider: Имя профиля, используемого при вызове без аргументов.
        ollama: Профиль локального сервинга (opt-in, модель задаёт стенд).
        mistral: Профиль Mistral AI.
        openai: Профиль OpenAI.
        deepseek: Профиль DeepSeek.
        custom: Именованные OpenAI-совместимые провайдеры.
        base_urls: Endpoint'ы по видам провайдеров для health-check.
        api_key_env_vars: Переменные окружения с ключами доступа.
        health_check_timeout: Таймаут health-check запроса (секунды).
        pricing: Тарифы моделей (`provider:model` или `model`) для расчёта `cost_usd`.
        models: Аргументы генерации по ключу `provider:model`.
        capabilities: Ручные reasoning-возможности по ключу `provider:model`.
        user_providers: Флаги и лимиты пользовательских провайдеров.
        server_provider: Серверный провайдер по умолчанию и его каталог моделей.
    """

    model_config = BaseAppConfig.build_config(env_prefix='LLM_')

    config_files: ClassVar[tuple[str, ...]] = ('config/llm.toml',)

    default_provider: str = LOCAL_PROVIDER_NAME
    ollama: LocalProviderProfile = LocalProviderProfile()
    mistral: MistralProfile = MistralProfile()
    openai: OpenAIProfile = OpenAIProfile()
    deepseek: DeepSeekProfile = DeepSeekProfile()
    custom: dict[str, CustomProviderProfile] = Field(default_factory=dict)
    base_urls: dict[ProviderKind, str] = Field(
        default_factory=lambda: {
            ProviderKind.OLLAMA: 'http://localhost:11434',
            ProviderKind.MISTRALAI: 'https://api.mistral.ai/v1',
            ProviderKind.OPENAI: 'https://api.openai.com/v1',
            ProviderKind.DEEPSEEK: 'https://api.deepseek.com/v1',
        }
    )
    api_key_env_vars: dict[ProviderKind, str] = Field(
        default_factory=lambda: {
            ProviderKind.MISTRALAI: 'MISTRAL_API_KEY',
            ProviderKind.OPENAI: 'OPENAI_API_KEY',
            ProviderKind.DEEPSEEK: 'DEEPSEEK_API_KEY',
            ProviderKind.OPENAI_COMPATIBLE: 'OPENAI_API_KEY',
        }
    )
    health_check_timeout: float = Field(default=5.0, gt=0)
    pricing: dict[str, ModelPricingSection] = Field(default_factory=dict)
    models: dict[str, ModelArgsSection] = Field(default_factory=dict)
    capabilities: dict[str, ReasoningCapabilitySection] = Field(default_factory=dict)
    user_providers: UserProvidersSection = UserProvidersSection()
    server_provider: ServerProviderSection = ServerProviderSection()

    @field_validator('default_provider', mode='before')
    @classmethod
    def _normalize_default_provider(cls, value: Any) -> Any:
        """Привести имя провайдера по умолчанию к нижнему регистру.

        Args:
            value: Сырое значение из источника конфигурации.

        Returns:
            Нормализованное имя либо исходное значение, если это не строка.
        """
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator('custom', mode='before')
    @classmethod
    def _normalize_custom_keys(cls, value: Any) -> Any:
        """Нормализовать имена кастомных провайдеров.

        Args:
            value: Сырое значение секции `custom`.

        Returns:
            Словарь с ключами в нижнем регистре либо исходное значение.
        """
        if not isinstance(value, dict):
            return value
        return {str(key).strip().lower(): item for key, item in value.items()}

    @field_validator('pricing', mode='before')
    @classmethod
    def _normalize_pricing_keys(cls, value: Any) -> Any:
        """Привести ключи тарифов (`provider:model`, `model`) к нижнему регистру."""
        if not isinstance(value, dict):
            return value
        return {str(key).strip().lower(): item for key, item in value.items()}

    @field_validator('models', mode='before')
    @classmethod
    def _normalize_model_keys(cls, value: Any) -> Any:
        """Нормализовать провайдера в ключах `[models.*]`, сохранив модель.

        Args:
            value: Сырая секция `models`.

        Returns:
            Словарь с ключами `provider:model`; провайдер в нижнем регистре.

        Raises:
            ValueError: Если ключ имеет неверный вид или дублируется после нормализации.
        """
        return normalize_prefixed_keys(value, field='models')

    @field_validator('capabilities', mode='before')
    @classmethod
    def _normalize_capability_keys(cls, value: Any) -> Any:
        """Нормализовать провайдера в ключах `[capabilities.*]`, сохранив модель."""
        return normalize_prefixed_keys(value, field='capabilities')

    @model_validator(mode='after')
    def _register_server_provider(self) -> LLMConfig:
        """Опубликовать серверного провайдера как профиль `server`.

        Чат собирает модель по паре `provider:model`, поэтому серверный
        провайдер должен быть обычным профилем конфига, а не отдельной веткой
        рантайма.

        Raises:
            ValueError: Провайдер включён, но адрес или модель не заданы.
        """
        section = self.server_provider
        if not section.enabled:
            return self
        base_url = section.base_url.strip().rstrip('/')
        if not base_url.lower().startswith(('http://', 'https://')):
            raise ValueError('server_provider.base_url обязан начинаться с http:// или https://')
        if not section.model.strip():
            raise ValueError('server_provider.model обязателен: селектору нужна модель по умолчанию')
        if SERVER_PROVIDER_NAME not in self.custom:
            self.custom[SERVER_PROVIDER_NAME] = CustomProviderProfile(
                model=section.model.strip(),
                label=section.label,
                models=(section.model.strip(),),
                no_auth=section.no_auth,
                credential_ref='LLM_SERVER_PROVIDER__API_KEY',
                base_url=base_url,
                api_key=section.api_key,
                default_headers=section.request_headers,
                timeout=section.timeout,
            )
        return self

    def price_for(self, provider: str | None, model: str | None) -> ModelPricingSection | None:
        """Вернуть тариф модели по точному ключу, модели или провайдеру.

        Args:
            provider: Имя профиля провайдера (`ollama`, `openai`, ...).
            model: Идентификатор модели.

        Returns:
            Тариф `ModelPricingSection` либо `None`, если цена не настроена.
        """
        norm_provider = (provider or '').strip().lower()
        norm_model = (model or '').strip().lower()
        for key in (f'{norm_provider}:{norm_model}', norm_model, norm_provider):
            if key in self.pricing:
                return self.pricing[key]
        return None

    def model_args(self, provider: str | None, model: str | None) -> ModelArgsSection | None:
        """Вернуть аргументы генерации для пары `provider:model`.

        Args:
            provider: Имя профиля провайдера.
            model: Идентификатор модели; регистр сохраняется.

        Returns:
            Секция `ModelArgsSection` либо `None`, если записи нет.
        """
        norm_provider = (provider or '').strip().lower()
        norm_model = (model or '').strip()
        if not norm_provider or not norm_model:
            return None
        return self.models.get(f'{norm_provider}:{norm_model}')

    def capability_override(self, provider: str | None, model: str | None) -> ReasoningCapabilitySection | None:
        """Вернуть ручное переопределение reasoning для пары `provider:model`.

        Args:
            provider: Имя профиля провайдера.
            model: Идентификатор модели; регистр сохраняется.

        Returns:
            Секция `ReasoningCapabilitySection` либо `None`.
        """
        norm_provider = (provider or '').strip().lower()
        norm_model = (model or '').strip()
        if not norm_provider or not norm_model:
            return None
        return self.capabilities.get(f'{norm_provider}:{norm_model}')

    def builtin_profiles(self) -> dict[str, ProviderProfile]:
        """Вернуть встроенные профили провайдеров.

        Returns:
            Словарь `имя -> профиль` для провайдеров, объявленных полями конфига.
        """
        return {
            LOCAL_PROVIDER_NAME: self.ollama,
            'mistral': self.mistral,
            'openai': self.openai,
            'deepseek': self.deepseek,
        }

    def provider_names(self) -> tuple[str, ...]:
        """Вернуть имена всех доступных провайдеров.

        Returns:
            Кортеж имён встроенных и кастомных провайдеров.
        """
        return (*self.builtin_profiles(), *self.custom)

    # Свойство базового конфига возвращает Environment; здесь сигнатура сужена
    # до профиля провайдера по имени — осознанное переопределение.
    def profile(self, name: str | None = None) -> ProviderProfile:  # ty: ignore[incompatible-property-override]
        """Вернуть профиль провайдера по имени.

        Args:
            name: Имя профиля; при `None` берётся `default_provider`.

        Returns:
            Профиль соответствующего провайдера.

        Raises:
            UnknownProviderError: Если профиль с таким именем не объявлен.
        """
        key = (name or self.default_provider).strip().lower()
        profiles = self.builtin_profiles()
        if key in profiles:
            return profiles[key]
        if key in self.custom:
            return self.custom[key]
        raise UnknownProviderError(key, self.provider_names())

    def _validate_profiles_and_models(self, known: set[str]) -> None:
        """Проверить аргументы профилей и каталога `[models.*]`.

        Args:
            known: Известные имена профилей провайдеров.

        Raises:
            ValueError: Если аргумент не поддержан провайдером или `params`
                перекрывает типизированное поле.
        """
        from src.agent_core.models.args import params_conflicts, validate_args_for_kind  # noqa: PLC0415 - разрыв цикла settings ↔ args

        profiles = {**self.builtin_profiles(), **self.custom}
        for name, profile in profiles.items():
            try:
                validate_args_for_kind(profile.provider_kind, profile)
            except ValueError as exc:
                raise ValueError(f'Профиль {name!r}: {exc}') from exc
            overridden = params_conflicts(profile.provider_kind, profile.params, profile)
            if overridden:
                raise ValueError(f'Профиль {name!r}: params перекрывает типизированные аргументы: {sorted(overridden)}')

        for key, entry in self.models.items():
            provider, _model = split_model_key(key)
            if provider not in known:
                raise ValueError(f'models[{key!r}]: провайдер {provider!r} отсутствует среди {sorted(known)}')
            base = self.profile(provider)
            try:
                validate_args_for_kind(base.provider_kind, entry)
            except ValueError as exc:
                raise ValueError(f'models[{key!r}]: {exc}') from exc
            overridden = params_conflicts(base.provider_kind, base.params, entry)
            if overridden:
                raise ValueError(
                    f'models[{key!r}]: params провайдера перекрывает типизированные аргументы: {sorted(overridden)}'
                )

        for key in self.capabilities:
            provider, _model = split_model_key(key)
            if provider not in known:
                raise ValueError(f'capabilities[{key!r}]: провайдер {provider!r} отсутствует среди {sorted(known)}')

    def check_invariants(self) -> None:
        """Проверить согласованность конфига LLM-слоя.

        Raises:
            ValueError: Если провайдер по умолчанию неизвестен, имена секций
                конфликтуют либо в production активен профиль без ключа доступа.
        """
        builtin = self.builtin_profiles()
        known = set(builtin) | set(self.custom)

        if self.default_provider not in known:
            raise ValueError(f'default_provider={self.default_provider!r} отсутствует среди {sorted(known)}')

        conflicts = set(builtin) & set(self.custom)
        if conflicts:
            raise ValueError(f'Имена custom-провайдеров конфликтуют со встроенными: {sorted(conflicts)}')

        self._validate_profiles_and_models(known)

        active = self.profile()
        if not self.is_production or not isinstance(active, ApiProviderProfile) or active.api_key is not None:
            return

        env_var = self.api_key_env_vars.get(active.provider_kind)
        if not env_var or not os.getenv(env_var):
            raise ValueError(f'В production профиль {self.default_provider!r} требует api_key (или {env_var})')
