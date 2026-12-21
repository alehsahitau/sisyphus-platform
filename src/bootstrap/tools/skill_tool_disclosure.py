"""Прогрессивное раскрытие deferred-инструментов общего агента.

`SkillsMiddleware` получает полный bundle как resolver и раскрывает
инструменты, перечисленные в `metadata.include_tools`, после успешного
`read_file` скилла. `ToolSearchMiddleware` остаётся запасным каналом поиска
(в bind-ветке — `tool_search`, в provider-native — серверный поиск).

`DeferredToolGateMiddleware` закрывает контракт «до скилла/поиска скрытый
инструмент не вызывается»: в bind-режиме он проверяет состояние раскрытия, а
при активном provider-native поиске пропускает вызов, поскольку поиск и
раскрытие схем выполняет сам провайдер, а полномочия всё равно проверяет
внутренний MCP-шлюз и HITL.
"""

from __future__ import annotations

import posixpath
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from deepagents.middleware.skills import SkillsMiddleware
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = [
    'DeferredToolGateMiddleware',
    'with_deferred_skill_tools',
    'with_native_tool_search_flag',
]


def _normalize_skill_path(path: str) -> str:
    """Нормализовать POSIX-путь скилла для сравнения с `read_file`."""
    return posixpath.normpath(path.strip())


def _target_skill_paths(skills: Sequence[Any], tool_name: str) -> set[str]:
    """Пути скиллов, чей `metadata.include_tools` называет инструмент."""
    targets: set[str] = set()
    for skill in skills:
        if not isinstance(skill, Mapping):
            continue
        metadata = skill.get('metadata')
        include = metadata.get('include_tools') if isinstance(metadata, Mapping) else None
        path = skill.get('path')
        if isinstance(include, str) and tool_name in include.split() and isinstance(path, str):
            targets.add(_normalize_skill_path(path))
    return targets


def _read_file_call_path(call: Mapping[str, Any]) -> tuple[str, str] | None:
    """Вернуть `(call_id, path)` для вызова `read_file` в сообщении ассистента."""
    if call.get('name') != 'read_file' or not call.get('id'):
        return None
    args = call.get('args')
    file_path = args.get('file_path') if isinstance(args, Mapping) else None
    if not isinstance(file_path, str):
        return None
    return str(call['id']), _normalize_skill_path(file_path)


def _pinned_skill_path(message: HumanMessage) -> str | None:
    """Вернуть нормализованный путь закреплённого скилла из сообщения."""
    extra = getattr(message, 'additional_kwargs', None)
    if not isinstance(extra, Mapping) or extra.get('lc_source') != 'pinned_skill':
        return None
    marker = extra.get('skill')
    path = marker.get('path') if isinstance(marker, Mapping) else None
    return _normalize_skill_path(path) if isinstance(path, str) else None


def _skill_read_discloses(skills: Sequence[Any], messages: Sequence[Any], tool_name: str) -> bool:
    """Найти успешное чтение скилла, чей `include_tools` называет инструмент."""
    targets = _target_skill_paths(skills, tool_name)
    if not targets:
        return False

    read_paths: dict[str, str] = {}
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls or ():
                parsed = _read_file_call_path(call)
                if parsed is not None:
                    read_paths[parsed[0]] = parsed[1]
        elif isinstance(message, ToolMessage):
            if message.status != 'error' and read_paths.get(str(message.tool_call_id)) in targets:
                return True
        elif isinstance(message, HumanMessage) and _pinned_skill_path(message) in targets:
            return True
    return False


def _native_tool_search_active(request: Any) -> bool:
    """Проверить, что текущий запуск использует сертифицированный native-поиск.

    Флаг `native_tool_search` выставляет фабрика агента по фактической модели
    запуска (`native_tool_search_provider`), поэтому неподдерживаемая модель или
    fallback-провайдер не открывают deferred-инструменты в обход гейта.
    """
    runtime = getattr(request, 'runtime', None)
    config = getattr(runtime, 'config', None) if runtime is not None else None
    metadata = config.get('metadata') if isinstance(config, Mapping) else None
    return isinstance(metadata, Mapping) and metadata.get('native_tool_search') is True


class DeferredToolGateMiddleware(AgentMiddleware[Any, Any, Any]):
    """Отклонять вызов deferred-инструмента до скилла, поиска или native-поиска.

    `ToolSearchMiddleware` скрывает схему, но не блокирует вызов по имени:
    инструмент остаётся в `ToolNode`. Этот гейт закрывает контракт для
    bind-ветки. При активном provider-native поиске схему раскрывает
    провайдер, поэтому гейт пропускает вызов (scope шлюза и HITL не
    ослабляются).
    """

    def __init__(
        self,
        *,
        deferred_tools: Sequence[str],
        native_tool_search_enabled: bool = False,
    ) -> None:
        """Запомнить имена deferred-инструментов и доступность native-ветки."""
        super().__init__()
        self.deferred_tools = frozenset(str(name) for name in deferred_tools if str(name))
        self.native_tool_search_enabled = bool(native_tool_search_enabled)

    def _allowed(self, request: Any, tool_name: str) -> bool:
        """Разрешён ли вызов: native-поиск, найденный `tool_search` или скилл."""
        if self.native_tool_search_enabled and _native_tool_search_active(request):
            return True
        state = request.state if isinstance(request.state, Mapping) else {}
        loaded = state.get('tool_search_loaded')
        if isinstance(loaded, Mapping) and tool_name in loaded:
            return True
        skills = state.get('skills_metadata')
        messages = state.get('messages')
        if not isinstance(skills, Sequence) or not isinstance(messages, Sequence):
            return False
        return _skill_read_discloses(skills, messages, tool_name)

    def _rejection(self, request: Any) -> ToolMessage | None:
        """Вернуть ошибочный `ToolMessage`, если скрытый инструмент ещё не раскрыт."""
        tool_call = request.tool_call
        tool_name = str(tool_call.get('name') or '')
        if tool_name not in self.deferred_tools:
            return None
        if self._allowed(request, tool_name):
            return None
        return ToolMessage(
            content=(f'Error: {tool_name!r} is not a valid tool yet: read a relevant skill or call tool_search first.'),
            tool_call_id=str(tool_call.get('id') or ''),
            name=tool_name,
            status='error',
        )

    def wrap_tool_call(
        self,
        request: Any,
        handler: Callable[[Any], Any],
    ) -> Any:
        """Заблокировать синхронный вызов нераскрытого инструмента."""
        rejected = self._rejection(request)
        if rejected is not None:
            return rejected
        return handler(request)

    async def awrap_tool_call(
        self,
        request: Any,
        handler: Callable[[Any], Awaitable[Any]],
    ) -> Any:
        """Заблокировать асинхронный вызов нераскрытого инструмента."""
        rejected = self._rejection(request)
        if rejected is not None:
            return rejected
        return await handler(request)


def with_native_tool_search_flag(spec: Any, *, enabled: bool) -> Any:
    """Синхронизировать native-флаг гейта с итоговой конфигурацией tool search."""
    existing = tuple(getattr(spec.capabilities, 'extra_middleware', ()) or ())
    rebuilt: list[Any] = []
    changed = False
    for item in existing:
        updated = item
        if isinstance(item, DeferredToolGateMiddleware) and item.native_tool_search_enabled != enabled:
            updated = DeferredToolGateMiddleware(
                deferred_tools=tuple(item.deferred_tools),
                native_tool_search_enabled=enabled,
            )
            changed = True
        rebuilt.append(updated)
    if not changed:
        return spec
    capabilities = spec.capabilities.model_copy(update={'extra_middleware': tuple(rebuilt)})
    return spec.model_copy(update={'capabilities': capabilities})


def with_deferred_skill_tools(
    spec: Any,
    *,
    bundle: Sequence[Any],
    native_tool_search_enabled: bool = False,
) -> Any:
    """Включить native deferred-раскрытие скиллов для общего агента.

    `SkillsMiddleware` получает полный bundle как resolver: после чтения скилла
    перечисленные в `metadata.include_tools` deferred-инструменты раскрываются
    модели. Гейт отклоняет вызов скрытого инструмента до чтения скилла или
    `tool_search` (кроме активного provider-native поиска).

    Args:
        spec: Спека с backend и объявленными `capabilities.skills`.
        bundle: Полный набор обёрток агента в исходном порядке.
        native_tool_search_enabled: Доступна ли provider-native ветка поиска.

    Raises:
        ValueError: У спеки нет backend или источников скиллов.
    """
    if spec.backend is None:
        raise ValueError(f'{spec.name}: deferred-раскрытие скиллов требует backend агента')
    sources = list(spec.capabilities.skills)
    if not sources:
        raise ValueError(f'{spec.name}: deferred-раскрытие скиллов требует объявленные skills')
    deferred = tuple(
        str(getattr(tool, 'name', ''))
        for tool in bundle
        if isinstance(getattr(tool, 'extras', None), dict) and tool.extras.get('defer_loading') is True
    )
    existing = tuple(getattr(spec.capabilities, 'extra_middleware', ()) or ())
    kept: list[Any] = []
    insert_at: int | None = None
    for item in existing:
        if isinstance(item, SkillsMiddleware):
            if insert_at is None:
                insert_at = len(kept)
            continue
        if isinstance(item, DeferredToolGateMiddleware):
            continue
        kept.append(item)
    skills_middleware = SkillsMiddleware(backend=spec.backend, sources=sources, tools=list(bundle))
    if insert_at is not None and insert_at <= len(kept):
        kept.insert(insert_at, skills_middleware)
    else:
        kept.append(skills_middleware)
    kept.append(
        DeferredToolGateMiddleware(
            deferred_tools=deferred,
            native_tool_search_enabled=native_tool_search_enabled,
        )
    )
    capabilities = spec.capabilities.model_copy(update={'extra_middleware': tuple(kept)})
    return spec.model_copy(update={'capabilities': capabilities})
