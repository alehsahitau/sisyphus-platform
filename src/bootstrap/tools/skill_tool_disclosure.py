"""Прогрессивное раскрытие action-инструментов по продуктовым скиллам.

Связь «агент → скрытые до чтения `SKILL.md` инструменты» задаёт composition
root: `agent_core` не знает продуктовых имён. deepagents `SkillsMiddleware`
получает эти инструменты отдельным списком и показывает их модели только после
успешного `read_file` тела навыка с `metadata.include_tools`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from deepagents.middleware.skills import SkillsMiddleware

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['SKILL_DISCLOSED_TOOLS', 'with_skill_tool_disclosure']

#: Узкий allow-list action-инструментов, которые скрываются до чтения скилла.
#: Read/статичные инструменты сюда не входят и всегда остаются видимыми модели.
#: В базовой поставке скиллы не скрывают action-инструменты: mapping пуст.
SKILL_DISCLOSED_TOOLS: dict[str, tuple[str, ...]] = {}


def with_skill_tool_disclosure(
    spec: Any,
    *,
    enabled: bool,
    bundle: Sequence[Any] | None = None,
) -> Any:
    """Настроить скрытие action-инструментов до прочтения `SKILL.md`.

    Args:
        spec: Спека агента с выбранными инструментами, backend и `skills`.
        enabled: Эффективный флаг после runtime-дефолтов; `False` возвращает
            полный видимый набор и удаляет прежний кастомный `SkillsMiddleware`.
        bundle: Полный выбранный bundle в исходном порядке. При `None` берётся
            `spec.tools`; повторное применение и откат передают тот же bundle.

    Returns:
        Спека с обновлёнными `tools` и `capabilities.extra_middleware`.

    Raises:
        ValueError: Если скрываемого action-инструмента нет в bundle, у спеки
            нет backend или объявленных источников скиллов при включённом флаге.
    """
    all_tools = tuple(spec.tools if bundle is None else bundle)
    disclosed_names = set(SKILL_DISCLOSED_TOOLS.get(spec.name, ()))
    tool_names = {str(getattr(tool, 'name', '')) for tool in all_tools}
    missing = sorted(disclosed_names - tool_names)
    if missing:
        raise ValueError(f'{spec.name}: в bundle нет action-инструментов скиллов: {missing}')

    visible = tuple(tool for tool in all_tools if str(getattr(tool, 'name', '')) not in disclosed_names)
    disclosed = tuple(tool for tool in all_tools if str(getattr(tool, 'name', '')) in disclosed_names)

    existing = tuple(getattr(spec.capabilities, 'extra_middleware', ()) or ())
    kept: list[Any] = []
    insert_at: int | None = None
    for item in existing:
        if isinstance(item, SkillsMiddleware):
            if insert_at is None:
                insert_at = len(kept)
            continue
        kept.append(item)

    if enabled and disclosed_names:
        if spec.backend is None:
            raise ValueError(f'{spec.name}: skill_tool_disclosure требует backend агента')
        sources = list(spec.capabilities.skills)
        if not sources:
            raise ValueError(f'{spec.name}: skill_tool_disclosure требует объявленные skills')
        middleware = SkillsMiddleware(
            backend=spec.backend,
            sources=sources,
            tools=list(disclosed),
        )
        if insert_at is not None and insert_at <= len(kept):
            kept.insert(insert_at, middleware)
        else:
            kept.append(middleware)

    capabilities = spec.capabilities.model_copy(update={'extra_middleware': tuple(kept)})
    return spec.model_copy(
        update={
            'tools': visible if enabled else all_tools,
            'capabilities': capabilities,
        }
    )
