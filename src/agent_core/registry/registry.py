"""Реестр спецификаций и кэш скомпилированных глубоких агентов (`AgentRegistry`).

Модуль реализует единую точку регистрации `AgentSpec`, валидации дерева
саб-агентов, проверки ролевого доступа (ACL) и кэширования `AgentHandle`
в памяти процесса (вне состояния UI-сессии, так как скомпилированные графы
`create_deep_agent` не сериализуются в JSON).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.agent_core.agents.factory import AgentHandle, build_agent
from src.agent_core.agents.settings import AgentRuntimeConfig, AgentSpec
from src.agent_core.harness import ensure_harness_profiles_registered
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from langchain_core.language_models import BaseChatModel

_log = get_logger(__name__)


class AgentRegistryError(Exception):
    """Базовая ошибка реестра агентов."""


class UnknownAgentError(AgentRegistryError):
    """Запрошен неизвестный идентификатор агента.

    Attributes:
        name: Запрошенное имя агента.
        available: Доступные имена агентов в реестре.
    """

    def __init__(self, name: str, available: tuple[str, ...] = ()) -> None:
        """Инициализировать ошибку неизвестного агента."""
        self.name = name
        self.available = available
        known = ', '.join(sorted(available)) if available else 'реестр пуст'
        super().__init__(f'Неизвестный агент {name!r}; доступные: {known}')


class AgentAccessDeniedError(AgentRegistryError):
    """Пользователь не имеет прав на выбор указанного агента (ACL)."""


def _is_ephemeral(spec: AgentSpec) -> bool:
    """Является ли спека эфемерной: её граф не кэшируется и не прогревается."""
    return bool(spec.metadata.get('ephemeral'))


def _validate_spec_tree(
    spec: AgentSpec,
    *,
    max_depth: int,
    depth: int = 0,
) -> None:
    """Проверить глубину вложенности и уникальность имён инструментов `SubAgentSpec`."""
    subagents = spec.capabilities.subagents
    if not subagents:
        return
    if depth >= max_depth:
        names = ', '.join(sub.name for sub in subagents)
        raise ValueError(
            f'Агент {spec.name!r}: саб-агенты уровня {depth + 1} превышают max_subagent_depth={max_depth} ({names})'
        )
    tool_names = [sub.delegation_tool_name for sub in subagents]
    duplicates = {name for name in tool_names if tool_names.count(name) > 1}
    if duplicates:
        raise ValueError(f'Агент {spec.name!r}: дублируются имена делегирования {sorted(duplicates)}')
    for sub in subagents:
        _validate_spec_tree(sub, max_depth=max_depth, depth=depth + 1)


class AgentRegistry:
    """Реестр `AgentSpec` уровня приложения с кэшем `AgentHandle` и `warmup()`.

    Attributes:
        default_agent: Имя агента по умолчанию.
    """

    def __init__(self, specs: Iterable[AgentSpec] = (), *, default_agent: str | None = None) -> None:
        """Инициализировать реестр агентов.

        Args:
            specs: Начальный набор `AgentSpec` для регистрации.
            default_agent: Имя агента по умолчанию; если не задано, выбирается первый.
        """
        self._specs: dict[str, AgentSpec] = {}
        self._handles: dict[str, AgentHandle] = {}
        self._default_agent: str | None = None
        self._default_checkpointer: Any = None
        self._default_store: Any = None
        self._binding_generation: int = 0
        self._middleware_deps: Any = None

        for spec in specs:
            self.register(spec)
        if default_agent is not None:
            if default_agent not in self._specs:
                raise UnknownAgentError(default_agent, self.names())
            self._default_agent = default_agent

    @property
    def default_agent(self) -> str | None:
        """Вернуть имя агента по умолчанию."""
        return self._default_agent

    @property
    def default_checkpointer(self) -> Any:
        """Вернуть `checkpointer`, привязанный к реестру на уровне процесса."""
        return self._default_checkpointer

    @property
    def default_store(self) -> Any:
        """Вернуть `store`, привязанный к реестру на уровне процесса."""
        return self._default_store

    @property
    def middleware_deps(self) -> Any:
        """Вернуть объект зависимостей middleware, привязанный к реестру (`None` до привязки)."""
        return self._middleware_deps

    @property
    def binding_generation(self) -> int:
        """Вернуть поколение привязки: сдвигается при смене зависимостей или персистентности."""
        return self._binding_generation

    def _bump_binding_generation(self, *, clear_cache: bool) -> None:
        """Сдвинуть поколение привязки и, при необходимости, сбросить кэш handle'ов.

        Handle, собранный параллельно с привязкой, увидит новое поколение и не
        попадёт в кэш со старым middleware-стеком или checkpointer'ом.
        """
        if clear_cache:
            self._handles.clear()
        self._binding_generation += 1

    def bind_middleware_deps(self, deps: Any) -> None:
        """Привязать зависимости middleware (очередь доставки сообщений).

        Скомпилированный граф захватывает middleware навсегда, поэтому смена
        зависимостей сбрасывает кэш handle'ов и сдвигает поколение привязки:
        параллельно собранный handle не должен остаться в кэше со старым стеком.
        """
        if deps is self._middleware_deps:
            return
        self._middleware_deps = deps
        self._bump_binding_generation(clear_cache=True)
        _log.debug(
            'зависимости middleware привязаны к реестру агентов',
            extra={'binding_generation': self._binding_generation},
        )

    def bind_persistence(self, *, checkpointer: Any = None, store: Any = None) -> None:
        """Привязать общий `checkpointer`/`store` процесса и сбросить кэш графов.

        Скомпилированный `AgentHandle` навсегда захватывает переданный ему
        `checkpointer`, поэтому после смены персистентности (например, fallback
        `AsyncPostgresSaver` -> `InMemorySaver()`) кэш обязан быть сброшен.

        Args:
            checkpointer: Checkpointer LangGraph уровня процесса.
            store: Store LangGraph уровня процесса.
        """
        cleared = self._default_checkpointer is not checkpointer or self._default_store is not store
        self._default_checkpointer = checkpointer
        self._default_store = store
        self._bump_binding_generation(clear_cache=cleared)
        _log.debug(
            'персистентность привязана к реестру агентов',
            extra={
                'cache_cleared': cleared,
                'store_bound': store is not None,
                'binding_generation': self._binding_generation,
            },
        )

    def register(
        self,
        spec: AgentSpec,
        *,
        is_default: bool = False,
        max_subagent_depth: int | None = None,
    ) -> None:
        """Зарегистрировать или обновить `AgentSpec` в реестре.

        Args:
            spec: Декларативная спека агента.
            is_default: Сделать ли этого агента дефолтным в реестре.
            max_subagent_depth: Предел глубины саб-агентов; при `None` берётся из
                `AgentRuntimeConfig`.
        """
        depth_limit = (
            max_subagent_depth if max_subagent_depth is not None else AgentRuntimeConfig.load().max_subagent_depth
        )
        _validate_spec_tree(spec, max_depth=depth_limit)

        previous = self._specs.get(spec.name)
        if previous is not None and previous == spec:
            # Идемпотентная регистрация не должна сбрасывать ни handle, ни
            # производные per-user кэши (они ключуются поколением привязки).
            if is_default or self._default_agent is None:
                self._default_agent = spec.name
            _log.debug(
                'спека агента уже зарегистрирована без изменений',
                extra={'agent_id': spec.name, 'is_default': self._default_agent == spec.name},
            )
            return

        self._specs[spec.name] = spec
        self._handles.pop(spec.name, None)
        if previous is not None:
            # Скомпилированный пользовательский граф захватывает tools и
            # middleware навсегда: смена спеки обязана сменить поколение.
            self._bump_binding_generation(clear_cache=False)
        if is_default or self._default_agent is None:
            self._default_agent = spec.name
        _log.debug(
            'спека агента зарегистрирована в реестре',
            extra={'agent_id': spec.name, 'is_default': self._default_agent == spec.name},
        )

    def names(self) -> tuple[str, ...]:
        """Вернуть кортеж всех зарегистрированных имён агентов."""
        return tuple(self._specs)

    def list_specs(self) -> tuple[AgentSpec, ...]:
        """Вернуть все зарегистрированные спеки в порядке регистрации."""
        return tuple(self._specs.values())

    def warmup_names(self) -> tuple[str, ...]:
        """Вернуть имена спек, которые собираются общим checkpointer'ом при прогреве."""
        return tuple(name for name, spec in self._specs.items() if not _is_ephemeral(spec))

    def get_spec(self, name: str | None = None) -> AgentSpec:
        """Получить `AgentSpec` по имени либо вернуть дефолтного агента.

        Args:
            name: Имя агента; при `None` используется `default_agent`.

        Returns:
            Зарегистрированный `AgentSpec`.

        Raises:
            UnknownAgentError: Если агент не найден или реестр пуст.
        """
        target = (name or self._default_agent or '').strip()
        if not target or target not in self._specs:
            _log.warning(
                'запрошен неизвестный агент в реестре',
                extra={'requested_agent': target or '<default>', 'available': list(self._specs)},
            )
            raise UnknownAgentError(target or '<default>', self.names())
        return self._specs[target]

    def allowed_specs(self, user_role: str | None = None) -> tuple[AgentSpec, ...]:
        """Вернуть спеки агентов, доступные для указанной роли пользователя.

        Спека с пустым `allowed_roles=()` считается публичной для всех ролей.

        Args:
            user_role: Роль пользователя (например, `'user'`, `'admin'`).

        Returns:
            Кортеж разрешённых `AgentSpec`.
        """
        normalized_role = (user_role or '').strip().lower()
        allowed: list[AgentSpec] = []
        for spec in self._specs.values():
            if not spec.allowed_roles or normalized_role in {r.lower() for r in spec.allowed_roles}:
                allowed.append(spec)
        return tuple(allowed)

    def check_access(self, name: str | None, *, user_role: str | None = None) -> AgentSpec:
        """Проверить серверный ACL при выборе агента из клиентского UI (`message.modes`).

        Args:
            name: Запрошенное имя агента.
            user_role: Роль текущего пользователя.

        Returns:
            Разрешённый `AgentSpec`.

        Raises:
            UnknownAgentError: Если агент не зарегистрирован.
            AgentAccessDeniedError: Если роль пользователя не входит в `spec.allowed_roles`.
        """
        spec = self.get_spec(name)
        if not spec.allowed_roles:
            return spec
        normalized_role = (user_role or '').strip().lower()
        allowed_set = {role.lower() for role in spec.allowed_roles}
        if normalized_role not in allowed_set:
            _log.warning(
                'отказ в доступе к агенту по роли пользователя (ACL)',
                extra={'agent_id': spec.name, 'user_role': user_role, 'allowed_roles': sorted(allowed_set)},
            )
            raise AgentAccessDeniedError(
                f'Роль {user_role!r} не имеет доступа к агенту {spec.name!r} (требуется: {sorted(allowed_set)})'
            )
        return spec

    async def get_handle(
        self,
        name: str | None = None,
        *,
        config: AgentRuntimeConfig | None = None,
        model: BaseChatModel | None = None,
        checkpointer: Any = None,
        store: Any = None,
        tracing: bool | None = None,
        cache: bool = True,
    ) -> AgentHandle:
        """Получить скомпилированный `AgentHandle` из кэша процесса либо собрать его.

        Args:
            name: Имя агента; при `None` используется `default_agent`.
            config: Runtime-конфигурация.
            model: Инжектируемая модель (при передаче `model`, `checkpointer` или
                `store` кэш по умолчанию обходится, если они не совпадают).
            checkpointer: Checkpointer LangGraph.
            store: Store LangGraph.
            tracing: Флаг трейсинга Phoenix.
            cache: Использовать ли кэш процесса.

        Returns:
            Готовый `AgentHandle`, собранный через `create_deep_agent`.
        """
        spec = self.get_spec(name)
        if _is_ephemeral(spec):
            raise AgentRegistryError(
                f'Агент {spec.name!r} эфемерный: используйте get_ephemeral_handle без общего checkpointer.'
            )
        use_cache = cache and model is None and checkpointer is None and store is None
        if use_cache and spec.name in self._handles:
            _log.debug('скомпилированный агент взят из кэша реестра', extra={'agent_id': spec.name})
            return self._handles[spec.name]

        # Поколение привязки: если за время сборки персистентность перепривязали,
        # готовый граф уже неактуален и в кэш попасть не должен.
        generation = self._binding_generation
        handle = await build_agent(
            spec,
            config=config,
            model=model,
            checkpointer=checkpointer if checkpointer is not None else self._default_checkpointer,
            store=store if store is not None else self._default_store,
            tracing=tracing,
            deps=self._middleware_deps,
        )
        if use_cache and self._binding_generation == generation:
            self._handles[spec.name] = handle
        return handle

    async def get_ephemeral_handle(
        self,
        name: str,
        *,
        config: AgentRuntimeConfig | None = None,
        model: BaseChatModel | None = None,
        tracing: bool | None = None,
    ) -> AgentHandle:
        """Собрать эфемерный граф без checkpointer, store и записи в кэш реестра.

        Нужен скрытым системным агентам (например, куратору памяти): их вызов
        не имеет пользовательского thread/user identity и не должен оседать в
        общем checkpointer или переживать рестарт процесса.

        Raises:
            AgentRegistryError: Если спека не помечена `metadata['ephemeral']`.
        """
        spec = self.get_spec(name)
        if not _is_ephemeral(spec):
            raise AgentRegistryError(f'Агент {spec.name!r} не помечен эфемерным.')
        return await build_agent(
            spec,
            config=config,
            model=model,
            checkpointer=None,
            store=None,
            tracing=tracing,
            deps=None,
        )

    async def warmup(
        self,
        *,
        names: Sequence[str] | None = None,
        config: AgentRuntimeConfig | None = None,
        model: BaseChatModel | None = None,
        checkpointer: Any = None,
        store: Any = None,
        tracing: bool | None = None,
    ) -> dict[str, AgentHandle]:
        """Прогреть `HarnessProfile` и скомпилировать графы агентов при старте приложения.

        Args:
            names: Подмножество имён для сборки; при `None` собираются все спеки.
            config: Runtime-настройки.
            model: Опциональная модель (для тестового прогрева).
            checkpointer: Общий checkpointer приложения.
            store: Общий store приложения.
            tracing: Флаг настройки трейсинга.

        Returns:
            Словарь `name -> AgentHandle` прогретых агентов.
        """
        ensure_harness_profiles_registered()
        if checkpointer is not None or store is not None:
            self.bind_persistence(
                checkpointer=checkpointer if checkpointer is not None else self._default_checkpointer,
                store=store if store is not None else self._default_store,
            )
        target_names = tuple(names) if names is not None else self.warmup_names()
        warmed: dict[str, AgentHandle] = {}
        for agent_name in target_names:
            spec = self.get_spec(agent_name)
            if _is_ephemeral(spec):
                raise AgentRegistryError(f'Эфемерный агент {spec.name!r} не прогревается общим checkpointer.')
            handle = await build_agent(
                spec,
                config=config,
                model=model,
                checkpointer=self._default_checkpointer,
                store=self._default_store,
                tracing=tracing,
                deps=self._middleware_deps,
            )
            self._handles[spec.name] = handle
            warmed[spec.name] = handle

        _log.info('реестр deep-агентов прогрет', extra={'agents': list(warmed)})
        return warmed

    def clear_cache(self) -> None:
        """Очистить кэш скомпилированных `AgentHandle` и сдвинуть поколение привязки.

        Производные кэши (per-user графы) ключуются поколением: без сдвига после
        `HarnessConfig.reload()` они продолжали бы отдавать граф со старым
        набором `excluded_tools` и middleware.
        """
        self._handles.clear()
        self._bump_binding_generation(clear_cache=False)

    def reset(self) -> None:
        """Полностью очистить реестр спек, кэш графов и привязку персистентности (для тестов)."""
        self._specs.clear()
        self._default_agent = None
        self._default_checkpointer = None
        self._default_store = None
        self._bump_binding_generation(clear_cache=True)


#: Глобальный реестр агентов по умолчанию на процесс.
_DEFAULT_REGISTRY = AgentRegistry()


def default_registry() -> AgentRegistry:
    """Вернуть единый на процесс экземпляр `AgentRegistry`."""
    return _DEFAULT_REGISTRY
