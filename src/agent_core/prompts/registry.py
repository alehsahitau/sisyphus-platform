"""Управление версиями системных промптов, привязка к Arize Phoenix и защита от Prompt Injection.

Включает:
    1. Локальный реестр канонических шаблонов промптов с версионированием (`PromptTemplateSpec`).
    2. Контекстный менеджер `prompt_trace_context(...)`, пробрасывающий `using_prompt_template`
       из `openinference.instrumentation` в спаны Arize Phoenix (с автоматическим скрытием
       значений пользовательских переменных при `capture_content=False`).
    3. Детерминированная обёртка изоляции недоверенных данных (`isolate_untrusted_block` и
       `compose_runtime_user_prompt`) для памяти и результатов инструментов.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from src.agent_core.agent_tracing import capture_content_enabled
from src.agent_core.prompts.loader import load_system_template
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable, Mapping

_log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class PromptTemplateSpec:
    """Версионируемый шаблон системного или прикладного промпта.

    Attributes:
        name: Уникальное имя шаблона (например, `'platform.assistant'`).
        version: Семантическая версия шаблона в git/Phoenix (например, `'1.0.0'`).
        template: Текст шаблона с именованными плейсхолдерами `{variable}`.
        description: Назначение шаблона.
    """

    name: str
    version: str
    template: str
    description: str = ''

    def render(self, **variables: str) -> str:
        """Отрендерить шаблон с переданными переменными."""
        return self.template.format(**variables) if variables else self.template


@dataclass(slots=True)
class PromptRegistry:
    """In-memory реестр канонических промптов с git-fallback."""

    _templates: dict[tuple[str, str], PromptTemplateSpec] = field(default_factory=dict)
    _latest_by_name: dict[str, str] = field(default_factory=dict)
    _subagent_templates: dict[str, PromptTemplateSpec] = field(default_factory=dict)

    def register(self, spec: PromptTemplateSpec) -> None:
        """Зарегистрировать версию шаблона промпта."""
        self._templates[(spec.name, spec.version)] = spec
        self._latest_by_name[spec.name] = spec.version

    def get(self, name: str, *, version: str | None = None) -> PromptTemplateSpec:
        """Получить шаблон промпта по имени и версии (при `version=None` — последнюю версию)."""
        resolved_version = version or self._latest_by_name.get(name)
        if not resolved_version or (name, resolved_version) not in self._templates:
            raise KeyError(f'Шаблон промпта {name!r} (version={version!r}) не найден в реестре')
        return self._templates[(name, resolved_version)]

    def register_subagent_prompt(
        self,
        key: str,
        template: str,
        *,
        version: str = '1.0.0',
        description: str = '',
    ) -> None:
        """Зарегистрировать переопределение промпта субагента по ключу `<agent>/<subagent>`.

        Args:
            key: Ключ `<agent>/<subagent>` (родитель/саб-агент).
            template: Текст системного промпта.
            version: Версия шаблона для трассировки.
            description: Назначение шаблона.

        Raises:
            ValueError: Если ключ не в формате `<agent>/<subagent>` или шаблон пуст.
        """
        normalized, spec = _build_subagent_prompt_spec(
            key,
            template,
            version=version,
            description=description,
        )
        self._subagent_templates[normalized] = spec

    def replace_subagent_prompts(
        self,
        prompts: Mapping[str, str],
        *,
        version: str = '1.0.0',
    ) -> None:
        """Атомарно заменить снимок переопределений промптов субагентов.

        Сначала валидируются все записи, затем словарь подменяется целиком:
        удалённый из конфигурации override исчезает, а ошибка в одной записи
        не оставляет реестр в полусобранном состоянии.

        Args:
            prompts: Отображение `<agent>/<subagent>` → текст промпта.
            version: Версия для новых записей (конфиг хранит только текст).

        Raises:
            ValueError: Если ключ или шаблон хотя бы одной записи некорректен.
        """
        replacement: dict[str, PromptTemplateSpec] = {}
        for key, template in prompts.items():
            normalized, spec = _build_subagent_prompt_spec(
                str(key),
                str(template),
                version=version,
                description='',
            )
            replacement[normalized] = spec
        # Замена ссылки атомарна для читателей в одном event loop.
        self._subagent_templates = replacement

    def subagent_prompt_spec(self, agent_name: str, subagent_name: str) -> PromptTemplateSpec | None:
        """Вернуть переопределение промпта субагента с именем и версией для трейсинга."""
        return self._subagent_templates.get(f'{agent_name}/{subagent_name}')

    def subagent_prompt(self, agent_name: str, subagent_name: str, *, default: str) -> str:
        """Вернуть промпт субагента: переопределение из реестра либо дефолт спеки."""
        override = self.subagent_prompt_spec(agent_name, subagent_name)
        return override.template if override is not None else default

    def subagent_prompt_keys(self) -> tuple[str, ...]:
        """Вернуть зарегистрированные ключи промптов субагентов."""
        return tuple(self._subagent_templates)

    def validate_subagent_prompt_keys(self, known_keys: Iterable[str]) -> None:
        """Проверить, что все переопределения ссылаются на существующего субагента.

        Raises:
            ValueError: Если в реестре есть ключ, которого нет среди известных
                пар `<agent>/<subagent>`.
        """
        unknown = sorted(set(self._subagent_templates) - set(known_keys))
        if unknown:
            raise ValueError(f'промпты субагентов ссылаются на неизвестные пары: {unknown}')

    def clear_subagent_prompts(self) -> None:
        """Сбросить переопределения промптов субагентов (тесты и перезагрузка конфига)."""
        self._subagent_templates = {}


def _build_subagent_prompt_spec(
    key: str,
    template: str,
    *,
    version: str,
    description: str,
) -> tuple[str, PromptTemplateSpec]:
    """Провалидировать и собрать `PromptTemplateSpec` субагента."""
    normalized = key.strip()
    parent, separator, child = normalized.partition('/')
    if not separator or not parent.strip() or not child.strip() or '/' in child:
        raise ValueError(f'ключ промпта субагента должен быть <agent>/<subagent>, получено {key!r}')
    if not template.strip():
        raise ValueError(f'промпт субагента {normalized!r} пуст')
    return normalized, PromptTemplateSpec(
        name=normalized,
        version=version,
        template=template,
        description=description,
    )


def _isolate_block(label: str, trust_level: str, raw_content: str) -> str:
    """Обернуть текст в XML-подобный блок с явным уровнем доверия.

    Экранирует закрывающий разделитель внутри `raw_content`, чтобы вложенный текст
    не мог выйти из контейнера и внедрить инструкции (Prompt Injection Defense).
    """
    safe_tag = ''.join(ch if ch.isalnum() or ch == '_' else '_' for ch in label.strip().lower()) or 'untrusted_data'
    closing = re.compile(rf'</\s*{re.escape(safe_tag)}\s*>', re.IGNORECASE)
    sanitized_body = closing.sub(f'<\\/{safe_tag}>', raw_content)
    return f'<{safe_tag} trust_level="{trust_level}">\n{sanitized_body.strip()}\n</{safe_tag}>'


def isolate_untrusted_block(label: str, raw_content: str) -> str:
    """Обернуть недоверенный внешний текст (память, веб) в блок `untrusted_data`."""
    return _isolate_block(label, 'untrusted_data', raw_content)


def isolate_user_request(raw_content: str) -> str:
    """Обернуть сообщение пользователя в блок `user_request`.

    Это канал инструкций человека, а не данных: политика остаётся в system prompt,
    а вложенные внешние документы внутри сообщения рассматриваются как данные.
    """
    return _isolate_block('user_request', 'user_request', raw_content)


def compose_runtime_user_prompt(
    user_message: str,
    *,
    memory_context: str | None = None,
    attached_context: str | None = None,
) -> str:
    """Собрать входное сообщение рантайма: память/контекст (данные) + запрос пользователя.

    Pinned-проекция и привязанный контекст идут отдельными блоками
    `untrusted_data`: это данные пользователя, а не инструкции. Статический
    system prompt агента остаётся выше, поэтому общий префикс провайдера не
    ломается.
    """
    parts: list[str] = []
    if memory_context and memory_context.strip():
        parts.append(isolate_untrusted_block('memory_context', memory_context))
    if attached_context and attached_context.strip():
        parts.append(isolate_untrusted_block('attached_context', attached_context))
    parts.append(isolate_user_request(user_message))
    return '\n\n'.join(parts)


def _set_prompt_span_attributes(spec: PromptTemplateSpec) -> None:
    """Записать имя и версию шаблона в текущий OTel-спан, не роняя сборку промпта."""
    try:
        from opentelemetry import trace  # noqa: PLC0415 - опциональная зависимость наблюдаемости
    except Exception:  # noqa: BLE001 - без OTel атрибуты просто не пишутся
        return
    span = trace.get_current_span()
    if span is None or not span.is_recording():
        return
    try:
        if spec.name:
            span.set_attribute('prompt.name', spec.name)
        if spec.version:
            span.set_attribute('prompt.version', spec.version)
    except Exception:  # noqa: BLE001 - наблюдаемость не должна ломать сборку промпта
        return


@contextmanager
def prompt_trace_context(
    spec: PromptTemplateSpec,
    *,
    variables: Mapping[str, Any] | None = None,
    capture_content: bool | None = None,
) -> Generator[None]:
    """Привязать метаданные `using_prompt_template` (OpenInference) к текущему спану Phoenix.

    При `capture_content=False` (настройка приватности PII) сырой текст шаблона и
    значения пользовательских переменных не передаются: вместо них ставится
    маркер `'<REDACTED>'`. Имя и версия шаблона дублируются атрибутами
    `prompt.name`/`prompt.version` активного спана.
    """
    try:
        from openinference.instrumentation import using_prompt_template  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    except ImportError:
        _log.debug(
            'OpenInference недоступен: метаданные шаблона не привязаны к спанам',
            extra={'error_type': 'ImportError'},
        )
        _set_prompt_span_attributes(spec)
        yield
        return

    effective_capture = capture_content_enabled() if capture_content is None else capture_content
    safe_vars: dict[str, Any] = {}
    if variables:
        safe_vars = dict(variables) if effective_capture else dict.fromkeys(variables, '<REDACTED>')
    safe_template = spec.template if effective_capture else '<REDACTED>'

    with using_prompt_template(
        template=safe_template,
        version=spec.version,
        variables=safe_vars,
    ):
        _set_prompt_span_attributes(spec)
        yield


#: Stem'ы системных промптов продуктовых агентов, регистрируемых в реестре
#: под именами `platform.<stem>`; субагентские дефолты резолвятся спекой.
_PRODUCT_AGENT_PROMPTS = (
    'assistant',
    'support_assistant',
    'research_assistant',
    'memory_curator',
    'skill_curator',
)


def _register_product_system_prompts(registry: PromptRegistry) -> PromptRegistry:
    """Зарегистрировать системные промпты продуктовых агентов из md-шаблонов.

    Тело и версия берутся из `system/<stem>.md` — единственного источника
    текста; реестр не хранит собственную копию промпта.
    """
    for stem in _PRODUCT_AGENT_PROMPTS:
        template = load_system_template(stem)
        registry.register(
            PromptTemplateSpec(
                name=f'platform.{stem}',
                version=template.version,
                description=template.description,
                template=template.body,
            )
        )
    return registry


_DEFAULT_PROMPT_REGISTRY = _register_product_system_prompts(PromptRegistry())


def default_prompt_registry() -> PromptRegistry:
    """Вернуть глобальный реестр канонических шаблонов промптов."""
    return _DEFAULT_PROMPT_REGISTRY


def load_configured_subagent_prompts(
    config: Any | None = None,
    *,
    registry: PromptRegistry | None = None,
) -> PromptRegistry:
    """Зарегистрировать переопределения промптов субагентов из конфигурации.

    Источник — `AgentRuntimeConfig.subagent_prompts` (`[subagent_prompts]` в
    `config/agents.toml`). Ключ `<agent>/<subagent>`; дефолтом остаётся текст
    `SubAgentSpec.system_prompt`, поэтому без записи поведение не меняется.
    Валидация ключей против известных пар выполняется сборкой реестра агентов.

    Args:
        config: Runtime-конфигурация; при `None` загружается `AgentRuntimeConfig`.
        registry: Целевой реестр; при `None` — глобальный.

    Returns:
        Реестр с зарегистрированными переопределениями.
    """
    target = registry or default_prompt_registry()
    if config is None:
        from src.agent_core.agents.settings import AgentRuntimeConfig  # noqa: PLC0415 - разрыв импортного цикла

        config = AgentRuntimeConfig.load()
    configured = getattr(config, 'subagent_prompts', {}) or {}
    target.replace_subagent_prompts({str(key): str(template) for key, template in configured.items()})
    return target


__all__ = [
    'PromptRegistry',
    'PromptTemplateSpec',
    'compose_runtime_user_prompt',
    'default_prompt_registry',
    'isolate_untrusted_block',
    'isolate_user_request',
    'load_configured_subagent_prompts',
    'prompt_trace_context',
]
