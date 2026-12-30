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
    from collections.abc import Generator, Mapping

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


def _register_async_subagent_rules(registry: PromptRegistry) -> PromptRegistry:
    """Зарегистрировать правила фонового делегирования из md-шаблона."""
    template = load_system_template('async_subagents')
    registry.register(
        PromptTemplateSpec(
            name='async_subagents.rules',
            version=template.version,
            description=template.description,
            template=template.body,
        )
    )
    return registry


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


_DEFAULT_PROMPT_REGISTRY = _register_async_subagent_rules(_register_product_system_prompts(PromptRegistry()))


def default_prompt_registry() -> PromptRegistry:
    """Вернуть глобальный реестр канонических шаблонов промптов."""
    return _DEFAULT_PROMPT_REGISTRY


def async_subagent_rules() -> str:
    """Вернуть текст правил фонового делегирования для системного промпта."""
    return default_prompt_registry().get('async_subagents.rules').template


__all__ = [
    'PromptRegistry',
    'PromptTemplateSpec',
    'async_subagent_rules',
    'compose_runtime_user_prompt',
    'default_prompt_registry',
    'isolate_untrusted_block',
    'isolate_user_request',
    'prompt_trace_context',
]
