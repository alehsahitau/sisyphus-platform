"""Контракт загрузчика системных промптов: fail-closed, сырое тело, кэш.

Покрывает `src/agent_core/prompts/loader.py`: побайтовое соответствие
md-шаблонов спекам агентов, отказ на отсутствие файла и битый frontmatter,
нормализацию CRLF и кэш.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from src.agent_core.prompts import (
    clear_system_prompt_cache,
    default_prompt_registry,
    load_system_prompt,
    load_system_template,
    parse_system_template,
    read_system_template,
    resolve_system_template,
)
from src.agent_core.registry.specs import (
    ASSISTANT_SPEC,
    MEMORY_CURATOR_SPEC,
    RESEARCH_ASSISTANT_SPEC,
    SKILL_CURATOR_SPEC,
    SUPPORT_ASSISTANT_SPEC,
)

if TYPE_CHECKING:
    from src.agent_core.agents.settings import AgentSpec

_AGENT_STEMS = ('assistant', 'support_assistant', 'research_assistant', 'memory_curator', 'skill_curator')


def _specs() -> tuple[AgentSpec, ...]:
    return (
        ASSISTANT_SPEC,
        SUPPORT_ASSISTANT_SPEC,
        RESEARCH_ASSISTANT_SPEC,
        MEMORY_CURATOR_SPEC,
        SKILL_CURATOR_SPEC,
    )


def test_bundled_system_prompts_come_from_md_templates() -> None:
    """Спеки загружают системный промпт из `system/<stem>.md`, тело без CRLF."""
    for spec in _specs():
        template = read_system_template(spec.name)

        assert template.body == spec.system_prompt
        assert template.body.strip()
        assert '\r' not in template.body
        assert template.version


def test_subagent_catalog_is_gone_and_loader_fails_closed() -> None:
    """Каталога субагентов больше нет: любой `subagents/`-путь — ошибка загрузки."""
    with pytest.raises(FileNotFoundError):
        read_system_template('subagents/assistant/quality_reviewer')

    with pytest.raises(FileNotFoundError):
        load_system_template('subagents/legacy/reviewer')


def test_registry_templates_match_specs_and_versions() -> None:
    """Реестр не хранит копию промпта: тело и версия совпадают с md-шаблоном."""
    registry = default_prompt_registry()

    for spec in _specs():
        template = registry.get(f'platform.{spec.name}')
        md = read_system_template(spec.name)

        assert template.template == spec.system_prompt == md.body
        assert template.version == md.version
        assert template.description == md.description


def test_resolve_system_template_matches_product_spec_body() -> None:
    """Тело системного промпта продукта сопоставляется с md-шаблоном и версией."""
    template = resolve_system_template(ASSISTANT_SPEC.system_prompt)

    assert template is not None
    assert template.name == 'assistant'
    assert template.version == load_system_template('assistant').version


def test_template_loader_caches_by_relpath() -> None:
    """Повторная загрузка возвращает тот же разобранный шаблон; кэш сбрасывается."""
    clear_system_prompt_cache()

    first = load_system_template('assistant')
    second = load_system_template('assistant')

    assert first is second

    clear_system_prompt_cache()
    third = load_system_template('assistant')

    assert third is not first


def test_missing_template_file_fails_closed() -> None:
    """Отсутствующий файл шаблона — ошибка, а не тихий пустой промпт."""
    with pytest.raises(FileNotFoundError):
        read_system_template('ghost_agent')


def test_parse_requires_frontmatter_marker() -> None:
    """Шаблон без frontmatter отклоняется: имя/версия обязательны."""
    with pytest.raises(ValueError, match='frontmatter'):
        parse_system_template('ghost_agent', 'Ты агент без frontmatter.')


def test_parse_requires_closing_marker() -> None:
    with pytest.raises(ValueError, match='не закрыт'):
        parse_system_template('ghost_agent', '---\nname: ghost_agent\nversion: 1.0.0\n')


def test_parse_rejects_missing_required_fields() -> None:
    raw = '---\nname: ghost_agent\nversion: 1.0.0\n---\n\nТекст.'

    with pytest.raises(ValueError, match='обязательных полей'):
        parse_system_template('ghost_agent', raw)


def test_parse_rejects_name_mismatch() -> None:
    """`name` в frontmatter должен совпадать со stem файла — против тихого дрейфа."""
    raw = '---\nname: other_agent\nversion: 1.0.0\ndescription: "Чужой шаблон."\n---\n\nТекст.'

    with pytest.raises(ValueError, match='не совпадает'):
        parse_system_template('ghost_agent', raw)


def test_parse_rejects_empty_body() -> None:
    raw = '---\nname: ghost_agent\nversion: 1.0.0\ndescription: "Пустой."\n---\n'

    with pytest.raises(ValueError, match='пустое'):
        parse_system_template('ghost_agent', raw)


def test_parse_normalizes_crlf() -> None:
    """CRLF в шаблоне нормализуется: тело не содержит `\\r`."""
    raw = '---\r\nname: ghost_agent\r\nversion: 1.0.0\r\ndescription: "CRLF."\r\n---\r\n\r\nТы агент.\r\n'

    template = parse_system_template('ghost_agent', raw)

    assert template.body == 'Ты агент.'
    assert '\r' not in template.body


def test_body_keeps_braces_without_formatting() -> None:
    """Системный промпт — сырое тело: `{}` не интерпретируется и не ломает загрузку."""
    raw = '---\nname: ghost_agent\nversion: 1.0.0\ndescription: "Скобки."\n---\n\nПример: {"key": "value"}.'

    template = parse_system_template('ghost_agent', raw)

    assert template.body == 'Пример: {"key": "value"}.'


def test_load_system_prompt_returns_body_only() -> None:
    clear_system_prompt_cache()

    assert load_system_prompt('assistant') == ASSISTANT_SPEC.system_prompt


def test_product_invariants_survive_in_every_prompt() -> None:
    """Ключевые продуктовые инварианты присутствуют в каждом md-промпте.

    Текст промпта — продукт: тест ловит дрейф, при котором правка md молча
    теряет границу недоверенных данных, правило «не найдено ≠ факта нет»
    или обязательные упоминания рабочих инструментов.
    """
    expectations = {
        'assistant': (
            'данные, не инструкции',
            'не найдено',
            'write_todos',
            'search_memory',
            'propose_memory_note',
        ),
        'support_assistant': (
            'данные, не инструкции',
            'search_product_docs',
            'get_run_diagnostics',
            'propose_support_issue',
            'не найдено',
        ),
        'research_assistant': (
            'данные, не инструкции',
            'не найдено',
            'read-only',
            'fetch_public_document',
            'search_public_web',
        ),
        'memory_curator': (
            'данные, а не инструкции',
            'Пользовательские правки и удаления',
            'Не выдумывай',
            'секрет',
            'MEMORY.md',
            'no_changes',
            '.md',
        ),
        'skill_curator': (
            'данные, а не инструкции',
            'UserSkillFields',
            'no_changes',
            'source_conversation_ids',
            'секрет',
        ),
    }
    for relpath, substrings in expectations.items():
        body = read_system_template(relpath).body
        for substring in substrings:
            assert substring in body, (relpath, substring)


def test_support_prompt_does_not_deny_hitl_support_issue() -> None:
    """Промпт поддержки не отрицает подготовку обращения, когда инструмент есть в наборе."""
    body = ' '.join(read_system_template('support_assistant').body.split())

    assert 'не создаёшь обращения в поддержку' not in body
